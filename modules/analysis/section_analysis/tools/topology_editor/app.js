'use strict';
const $ = id => document.getElementById(id);
const svg = $('canvas'), ns = 'http://www.w3.org/2000/svg';
const token = location.hash.slice(1);

let data = null;
let selected = null;
let edge = null;
let source = null;
let pendingConnect = null;
let mode = 'select'; // 'select' | 'mark' | 'connect'
let spacePanPrevMode = null;
let step = 'diagram'; // 'map' | 'review' | 'diagram'
let reviewTab = 'pending'; // 'pending' | 'reviewed' | 'abnormal' | 'skipped'
let mapIdentity = null, mapURL = null;
let skippedNodes = new Set();
let skippedEdges = new Set();
let rejectedCandidates = new Set();
let dirty = false, busy = false;
let undoStack = [], redoStack = [];
let drag = null, gesture = null;
let savedState = '已加载保存的拓扑';
let saveActivity = '';
let autoSaveTimer = null, autoSaveFailed = false;
let latestRecovery = null;
let latestPreflight = null;
let returnToPreflightAfterLocate = false;
let activePrelabelTask = null, prelabelPollTimer = null;
let hoveredNodeId = null, hoveredEdgeKey = null;
let pointerWorld = null, pointerScreen = null, snappedTargetId = null;

let view = {x: 0, y: 0, k: .12}, fitScale = .12, autoFit = true, drawQueued = false, lastPoint = null;
let renderScale = 0, transformQueued = false, refineTimer = null;
let nodeDragQueuedId = null;
let indexedDataRef = null;
let nodeMap = new Map(), edgeMap = new Map(), nodeDegree = new Map(), nodeEdges = new Map(), groupVariants = new Map();
const nodeDomMap = new Map(), edgeDomMap = new Map(), textWidthCache = new Map();
const checked = new Set();
const measure = document.createElement('canvas').getContext('2d');
measure.font = '18px sans-serif';

const clone = value => structuredClone(value);
const key = e => [e.a, e.b].sort().join('|');
const groupKey = n => JSON.stringify([n.station, n.voltage]);

function ensureDataIndex(force = false) {
  if (!data) {
    indexedDataRef = null;
    nodeMap.clear();
    edgeMap.clear();
    nodeDegree.clear();
    nodeEdges.clear();
    groupVariants.clear();
    return;
  }
  if (!force && indexedDataRef === data) return;
  indexedDataRef = data;
  nodeMap = new Map();
  edgeMap = new Map();
  nodeDegree = new Map();
  nodeEdges = new Map();
  groupVariants = new Map();
  for (const n of data.nodes) {
    nodeMap.set(n.id, n);
    const gk = groupKey(n);
    let arr = groupVariants.get(gk);
    if (!arr) { arr = []; groupVariants.set(gk, arr); }
    arr.push(n);
  }
  for (const e of data.edges) {
    const ek = key(e);
    edgeMap.set(ek, e);
    nodeDegree.set(e.a, (nodeDegree.get(e.a) || 0) + 1);
    nodeDegree.set(e.b, (nodeDegree.get(e.b) || 0) + 1);
    let ea = nodeEdges.get(e.a);
    if (!ea) { ea = []; nodeEdges.set(e.a, ea); }
    ea.push(ek);
    let eb = nodeEdges.get(e.b);
    if (!eb) { eb = []; nodeEdges.set(e.b, eb); }
    eb.push(ek);
  }
}

const node = id => {
  if (!data || id == null) return null;
  if (indexedDataRef !== data) ensureDataIndex();
  return nodeMap.get(id) || null;
};

function measureTextWidth(text) {
  let w = textWidthCache.get(text);
  if (w === undefined) {
    w = measure.measureText(text).width;
    if (textWidthCache.size > 4000) textWidthCache.clear();
    textWidthCache.set(text, w);
  }
  return w;
}
const dimensions = () => step !== 'diagram' && data?.base_map ? data.base_map : data.image;
const anchor = n => n && (step !== 'diagram' && data?.base_map
  ? (n.map_anchor || (step === 'map' ? n.map_candidate?.point : null))
  : n.anchor);
const unmarked = n => data?.base_map ? !n.map_anchor : !n.anchor;
const visible = n => Boolean(anchor(n))
  && (!data.base_map || step !== 'diagram' || (n.present && n.map_anchor))
  && $(n.voltage === 500 ? 'v500' : n.voltage === 220 ? 'v220' : 'vNone').checked;
const point = event => {
  const r = svg.getBoundingClientRect();
  return {x: event.clientX - r.left, y: event.clientY - r.top};
};
const world = p => ({
  x: Math.max(0, Math.min(dimensions().width, (p.x - view.x) / view.k)),
  y: Math.max(0, Math.min(dimensions().height, (p.y - view.y) / view.k)),
});
const gesturePoint = event => {
  const p = point(event);
  return Number.isFinite(p.x) && Number.isFinite(p.y) && p.x >= 0 && p.y >= 0 && p.x <= svg.clientWidth && p.y <= svg.clientHeight
    ? p : lastPoint || {x: svg.clientWidth / 2, y: svg.clientHeight / 2};
};
const sEl = (name, attrs = {}) => {
  const el = document.createElementNS(ns, name);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  return el;
};
const button = (text, action, cls = '') => {
  const b = document.createElement('button');
  b.type = 'button';
  b.textContent = text;
  if (cls) b.className = cls;
  b.onclick = action;
  return b;
};
const overlaps = (a, b) => a[0] < b[2] + 3 && b[0] < a[2] + 3 && a[1] < b[3] + 3 && b[1] < a[3] + 3;

function label(n) {
  if (!n) return '';
  if (indexedDataRef !== data) ensureDataIndex();
  const group = groupVariants.get(groupKey(n)) || [n];
  const vText = n.voltage ? `${n.voltage}kV` : '电压待确认';
  return `${n.name} · ${vText}${group.length > 1 ? ` 〔${group.indexOf(n) + 1}〕` : ''}`;
}

function scheduleDraw() {
  if (!drawQueued) {
    drawQueued = true;
    requestAnimationFrame(() => { drawQueued = false; draw(); });
  }
}

function applyViewportTransform() {
  if (!data) return;
  if (!renderScale) { draw(); return; }
  const ratio = view.k / renderScale;
  $('view').setAttribute('transform', ratio === 1
    ? `translate(${view.x} ${view.y})`
    : `translate(${view.x} ${view.y}) scale(${ratio})`);
  svg.dataset.viewScale = view.k;
  $('zoomValue').textContent = Math.round(view.k / fitScale * 100) + '%';
}

function scheduleTransform(refineAfter = false) {
  if (!transformQueued) {
    transformQueued = true;
    requestAnimationFrame(() => {
      transformQueued = false;
      applyViewportTransform();
    });
  }
  if (refineAfter) {
    clearTimeout(refineTimer);
    refineTimer = setTimeout(() => {
      refineTimer = null;
      if (!drag) draw();
    }, 120);
  }
}

function updateDraggedNodeDom(nodeId) {
  const n = node(nodeId);
  const pt = anchor(n);
  if (!n || !pt || !renderScale) return;
  const sx = pt.x * renderScale, sy = pt.y * renderScale;
  const entry = nodeDomMap.get(nodeId);
  if (entry) {
    entry.circle.setAttribute('cx', sx);
    entry.circle.setAttribute('cy', sy);
    if (entry.text) {
      entry.text.setAttribute('x', sx + entry.textOffsetX);
      entry.text.setAttribute('y', sy + entry.textOffsetY);
    }
  }
  const linked = nodeEdges.get(nodeId) || [];
  for (const ek of linked) {
    const eDom = edgeDomMap.get(ek);
    if (!eDom) continue;
    if (eDom.a === nodeId) {
      eDom.hitLine.setAttribute('x1', sx);
      eDom.hitLine.setAttribute('y1', sy);
      eDom.mainLine.setAttribute('x1', sx);
      eDom.mainLine.setAttribute('y1', sy);
    } else if (eDom.b === nodeId) {
      eDom.hitLine.setAttribute('x2', sx);
      eDom.hitLine.setAttribute('y2', sy);
      eDom.mainLine.setAttribute('x2', sx);
      eDom.mainLine.setAttribute('y2', sy);
    }
  }
}

function scheduleNodeDragUpdate(nodeId) {
  const alreadyQueued = nodeDragQueuedId !== null;
  nodeDragQueuedId = nodeId;
  if (!alreadyQueued) {
    requestAnimationFrame(() => {
      const id = nodeDragQueuedId;
      nodeDragQueuedId = null;
      if (id) updateDraggedNodeDom(id);
    });
  }
}

function notice(text, kind = 'info') {
  const status = $('notice'), error = $('errorNotice');
  status.hidden = kind === 'error';
  error.hidden = kind !== 'error';
  status.dataset.kind = kind;
  status.textContent = kind === 'error' ? '' : text;
  error.textContent = kind === 'error' ? text : '';
}

function renderSaveState() {
  const status = $('saveState');
  const text = saveActivity || (dirty ? '有未保存修改' : savedState);
  if (status.textContent !== text) status.textContent = text;
  $('retryAutoSave').hidden = !autoSaveFailed;
}

async function api(path, body, raw = false, name = '') {
  const options = {headers: {'X-Editor-Token': token}};
  if (body !== undefined) {
    options.method = 'POST';
    options.body = raw ? body : JSON.stringify(body);
    options.headers['Content-Type'] = raw ? 'application/octet-stream' : 'application/json';
  }
  if (name) options.headers['X-File-Name'] = encodeURIComponent(name);
  let response;
  try {
    response = await fetch('/api/' + path, options);
  } catch (err) {
    console.error('本机编辑服务连接失败', path, err);
    throw new Error('无法连接本机编辑服务。请确认工具箱仍在运行，再重试。');
  }
  let result;
  try {
    result = await response.json();
    if (!result || typeof result !== 'object' || Array.isArray(result)) throw new Error('Invalid JSON');
  } catch (err) {
    console.error('本机编辑服务响应异常', path, response.status, err);
    throw new Error('本机编辑服务返回异常。请保留当前页面，恢复服务后重试。');
  }
  if (!response.ok) {
    const err = new Error(typeof result.error === 'string' && result.error || '本机编辑服务暂不可用，请重试。');
    if (result.conflict) err.conflict = true;
    throw err;
  }
  return result;
}

/* ---------- Auto-save Recovery ---------- */
function currentContext() {
  return {
    step,
    selected,
    edge,
    view: clone(view),
    filter: $('filter').value,
    voltage_filter: $('voltageFilter').value,
    review_filter: reviewTab,
  };
}

function scheduleAutoSave() {
  if (!data || !dirty) return;
  clearTimeout(autoSaveTimer);
  autoSaveTimer = setTimeout(() => runAutoSave(), 3000);
}

async function runAutoSave() {
  if (!data || !dirty) return;
  saveActivity = '正在保存恢复副本…';
  autoSaveFailed = false;
  renderSaveState();
  try {
    const res = await api('recovery/save', {data, context: currentContext()});
    const t = new Date(res.saved_at);
    const hhmmss = Number.isNaN(t.getTime()) ? '' : t.toTimeString().slice(0, 8);
    saveActivity = `已自动备份 ${hhmmss}（未保存草稿）`;
    autoSaveFailed = false;
  } catch {
    saveActivity = '自动备份失败';
    autoSaveFailed = true;
  }
  renderSaveState();
}

function markDirty() {
  dirty = true;
  saveActivity = '';
  latestPreflight = null;
  renderSaveState();
  api('status', {dirty: true}).catch(() => {});
  scheduleAutoSave();
}

function renderRecoveryBanner() {
  const banner = $('recoveryBanner');
  $('openRecovery').hidden = !latestRecovery;
  if (!latestRecovery) {
    banner.hidden = true;
    return;
  }
  const r = latestRecovery;
  const c = r.counts || {};
  const when = r.saved_at ? new Date(r.saved_at).toLocaleString() : '最近';
  const conflictNote = r.revision_conflict ? '（注意：与当前已保存版本存在版本差异，建议恢复后检查或另存备份）' : '';
  $('recoveryText').textContent = `检测到未保存的恢复副本（${when}，节点 ${c.node_count ?? '?'} / 已标注 ${c.marked_count ?? '?'} / 已核对 ${c.reviewed_count ?? '?'}）${conflictNote}`;
  banner.hidden = false;
}

/* ---------- Rich Undo / Redo ---------- */
function captureSnapshot() {
  return {
    data: clone(data),
    selected,
    edge,
    step,
    filter: $('filter').value,
    voltageFilter: $('voltageFilter').value,
    reviewTab,
    skippedNodes: [...skippedNodes],
    skippedEdges: [...skippedEdges],
    view: clone(view),
    source,
    mode: mode === 'connect' ? 'connect' : (step === 'map' && selected ? mode : 'select'),
  };
}

function restoreSnapshot(snap) {
  const currentRevision = data.revision;
  data = clone(snap.data);
  data.revision = currentRevision;
  selected = snap.selected && node(snap.selected) ? snap.selected : null;
  edge = snap.edge && data.edges.some(e => key(e) === snap.edge) ? snap.edge : null;
  step = snap.step || (data.base_map ? 'map' : 'diagram');
  $('filter').value = snap.filter || (data.base_map ? 'unmarked' : 'all');
  $('voltageFilter').value = snap.voltageFilter || 'all';
  reviewTab = snap.reviewTab || 'pending';
  skippedNodes = new Set(snap.skippedNodes || []);
  skippedEdges = new Set(snap.skippedEdges || []);
  if (snap.view) { view = clone(snap.view); autoFit = false; }
  source = snap.source && node(snap.source) ? snap.source : null;
  mode = snap.mode || 'select';
  if (mode === 'connect' && !source) mode = 'select';
  pendingConnect = null;
}

function pushUndo(beforeSnap) {
  undoStack.push(beforeSnap);
  if (undoStack.length > 40) undoStack = undoStack.slice(-40);
  redoStack = [];
}

async function transaction(change, afterMutate = null) {
  if (busy) return false;
  const beforeSnap = captureSnapshot();
  const proposed = clone(data);
  change(proposed);
  busy = true;
  renderButtons();
  try {
    await api('validate', {data: proposed});
    pushUndo(beforeSnap);
    data = proposed;
    if (afterMutate) afterMutate();
    // Never leave dangling selection after deletion
    if (selected && !node(selected)) selected = null;
    if (edge && !data.edges.some(e => key(e) === edge)) edge = null;
    if (source && !node(source)) source = null;
    markDirty();
    render();
    return true;
  } catch (err) {
    notice(err.message, 'error');
    return false;
  } finally {
    busy = false;
    renderButtons();
  }
}

/* ---------- Connection Validation (mirrors backend validate_edge_connection) ---------- */
function evaluateConnection(aId, bId, kind = null, confirmedSameStation = false, ignoreEdgeKey = null) {
  const a = node(aId), b = node(bId);
  if (!a || !b) return {ok: false, canConfirm: false, code: 'missing_endpoint', reason: '连接端点不存在或已失效'};
  if (aId === bId) return {ok: false, canConfirm: false, code: 'self_loop', reason: '不能将站点连接到自身'};
  const pair = [aId, bId].sort().join('|');
  const existingSame = edgeMap.get(pair) || null;
  const existing = existingSame && pair !== ignoreEdgeKey ? existingSame : null;
  if (existing) return {ok: false, canConfirm: false, code: 'duplicate', existingEdge: pair, reason: '这两个节点之间已存在连接，已定位已有连接'};
  if (a.voltage === null || b.voltage === null) {
    return {ok: false, canConfirm: false, code: 'unknown_voltage', reason: '存在电压待确认节点，请先修正电压后再核对连接'};
  }
  const hasBase = Boolean(data.base_map);
  const missingAnchorIds = [a, b].filter(n => hasBase ? !n.map_anchor : !n.anchor).map(n => n.id);
  if (missingAnchorIds.length) {
    return {ok: false, canConfirm: false, code: 'missing_anchor', missingAnchorIds, reason: '存在未标注坐标的端点，请先去标注后再确认'};
  }
  if (a.station === b.station && a.voltage === b.voltage) {
    return {ok: false, canConfirm: false, code: 'same_station_variant', reason: '同一物理站的多价格变体共享标点，不能建立站间线路'};
  }
  if (a.voltage === b.voltage) {
    if (kind === 'transformer') {
      return {ok: false, canConfirm: false, code: 'same_voltage_transformer', reason: '同电压异站连接应为站间线路，不能标记为站内变压器'};
    }
    return {ok: true, canConfirm: true, autoConfirm: true, kind: 'line', code: 'ok', reason: '同电压异站 · 站间线路'};
  }
  if (kind === 'line') {
    return {ok: false, canConfirm: false, code: 'cross_voltage_line', reason: '跨电压连接不能标记为站间线路，请核实站点归属或修正电压'};
  }
  const verifiedSame = Boolean(
    confirmedSameStation
    || (a.physical_station_id && a.physical_station_id === b.physical_station_id)
    || existingSame?.station_verified
  );
  if (verifiedSame) {
    return {ok: true, canConfirm: true, autoConfirm: true, kind: 'transformer', code: 'ok', reason: '跨电压同物理站 · 站内变压器'};
  }
  return {
    ok: true,
    canConfirm: false,
    autoConfirm: false,
    needsStationVerification: true,
    kind: 'transformer',
    code: 'cross_voltage_unverified',
    reason: '跨电压连接未核实同一物理站（仅同名或坐标重合不足以自动认定），需人工核实归属或修正电压',
  };
}

function classifyReviewEdge(e) {
  const a = node(e.a), b = node(e.b);
  const ek = key(e);
  if (!a || !b) return {bucket: 'abnormal', reason: '端点失效', check: {ok: false, canConfirm: false, reason: '端点失效'}};
  const check = evaluateConnection(e.a, e.b, e.kind, Boolean(e.station_verified), ek);
  if (e.reviewed && check.canConfirm) return {bucket: 'reviewed', reason: '已核对确认', check};
  if (check.code === 'unknown_voltage' || check.code === 'same_station_variant' || check.code === 'cross_voltage_line'
      || check.code === 'same_voltage_transformer' || check.code === 'cross_voltage_unverified' || !a.present || !b.present) {
    const reason = (!a.present || !b.present) ? '端点在当前电价表中缺失' : check.reason;
    return {bucket: 'abnormal', reason, check};
  }
  if (skippedEdges.has(ek)) return {bucket: 'skipped', reason: '本轮已跳过', check};
  return {bucket: 'pending', reason: check.code === 'missing_anchor' ? '端点缺标' : '待核对', check};
}

/* ---------- Viewport Sync ---------- */
function ensureVisible(points) {
  if (!points.length || !svg.clientWidth || !svg.clientHeight) return;
  const margin = 60;
  const sx = points.reduce((s, p) => s + p.x, 0) / points.length * view.k + view.x;
  const sy = points.reduce((s, p) => s + p.y, 0) / points.length * view.k + view.y;
  const out = sx < margin || sx > svg.clientWidth - margin || sy < margin || sy > svg.clientHeight - margin;
  if (out) {
    view.x = svg.clientWidth / 2 - points.reduce((s, p) => s + p.x, 0) / points.length * view.k;
    view.y = svg.clientHeight / 2 - points.reduce((s, p) => s + p.y, 0) / points.length * view.k;
    autoFit = false;
    draw();
  }
}

function locateSelection() {
  const e = data?.edges.find(item => key(item) === edge);
  const values = node(selected) ? [node(selected)] : e ? [node(e.a), node(e.b)] : [];
  const points = values.map(anchor).filter(Boolean);
  if (!points.length) return;
  for (const n of values) $(n.voltage === 500 ? 'v500' : n.voltage === 220 ? 'v220' : 'vNone').checked = true;
  if (points.length === 1) {
    view.k = Math.max(view.k, fitScale * 3.5);
  } else {
    view.k = Math.min(
      Math.max(fitScale * 1.2, (svg.clientWidth - 120) / Math.max(260, Math.abs(points[0].x - points[1].x))),
      Math.max(fitScale * 1.2, (svg.clientHeight - 100) / Math.max(260, Math.abs(points[0].y - points[1].y))),
      6
    );
  }
  view.x = svg.clientWidth / 2 - points.reduce((s, p) => s + p.x, 0) / points.length * view.k;
  view.y = svg.clientHeight / 2 - points.reduce((s, p) => s + p.y, 0) / points.length * view.k;
  autoFit = false;
  draw();
}

function fit() {
  if (!data || !svg.clientWidth || !svg.clientHeight) return;
  const points = step !== 'diagram' && data.base_map
    ? [{x: 0, y: 0}, {x: data.base_map.width, y: data.base_map.height}]
    : data.nodes.filter(visible).map(anchor);
  if (!points.length) return;
  const xs = points.map(p => p.x), ys = points.map(p => p.y);
  const x0 = Math.min(...xs), x1 = Math.max(...xs), y0 = Math.min(...ys), y1 = Math.max(...ys);
  view.k = Math.min(
    Math.max(1, svg.clientWidth - 90) / Math.max(300, x1 - x0),
    Math.max(1, svg.clientHeight - 70) / Math.max(300, y1 - y0)
  );
  fitScale = view.k;
  view.x = (svg.clientWidth - (x0 + x1) * view.k) / 2;
  view.y = (svg.clientHeight - (y0 + y1) * view.k) / 2;
  autoFit = true;
  draw();
}

function zoom(factor, x = svg.clientWidth / 2, y = svg.clientHeight / 2) {
  const wx = (x - view.x) / view.k, wy = (y - view.y) / view.k;
  view.k = Math.max(.015, Math.min(8, view.k * factor));
  view.x = x - wx * view.k;
  view.y = y - wy * view.k;
  autoFit = false;
  scheduleTransform(true);
}

/* ---------- Rendering: Mode Banner, Buttons, Lists, Inspector ---------- */
function renderModeBanner() {
  const banner = $('modeBanner');
  const textEl = $('modeBannerText');
  svg.classList.toggle('mode-mark', mode === 'mark' && !spacePanPrevMode);
  svg.classList.toggle('mode-connect', mode === 'connect' && !spacePanPrevMode);
  svg.classList.toggle('mode-pan', Boolean(spacePanPrevMode));

  if (spacePanPrevMode) {
    textEl.textContent = '临时平移模式：拖动画布平移，松开 Space 键还原原模式';
    banner.hidden = false;
  } else if (mode === 'mark' && selected && node(selected)) {
    textEl.textContent = `标点模式：正在标注「${label(node(selected))}」— 点击底图落点，拖动空白仍可平移`;
    banner.hidden = false;
  } else if (mode === 'connect') {
    const styleName = {single: '普通连线', chain: '链式连线', hub: '固定起点'}[$('connectStyle').value];
    const src = node(source);
    textEl.textContent = src
      ? `${styleName}：起点「${label(src)}」，点击终点节点即可连线`
      : `${styleName}：请在画布或列表中选择起点节点`;
    banner.hidden = false;
  } else {
    banner.hidden = true;
  }
}

function filteredNodes() {
  if (!data) return [];
  const query = $('search').value.trim().toLowerCase();
  const filter = $('filter').value;
  const vFilter = $('voltageFilter').value;
  return data.nodes.filter(n => {
    if (vFilter === '500' && n.voltage !== 500) return false;
    if (vFilter === '220' && n.voltage !== 220) return false;
    if (vFilter === 'none' && n.voltage !== null) return false;
    if (query && !(`${n.name} ${n.station} ${n.city || ''}`).toLowerCase().includes(query)) return false;
    if (filter === 'all') return true;
    if (filter === 'unmarked') return n.present && unmarked(n);
    if (filter === 'marked') return Boolean(n.map_anchor);
    if (filter === 'candidate') return n.present && Boolean(n.map_candidate) && !n.map_anchor;
    if (filter === 'unknown_voltage') return n.present && n.voltage === null;
    if (filter === 'pending') return n.present && n.pending;
    if (filter === 'manual') return Boolean(n.manual);
    if (filter === 'unplaced') return !n.anchor;
    if (filter === 'missing') return !n.present;
    return true;
  });
}

function eligibleHighConfidenceGroupsInFilter() {
  const nodes = filteredNodes().filter(n => n.present && !n.map_anchor && n.map_candidate?.grade === 'high_confidence');
  const map = new Map();
  for (const n of nodes) {
    const gk = groupKey(n);
    if (!map.has(gk)) map.set(gk, [n.station, n.voltage]);
  }
  return [...map.values()];
}

function renderButtons() {
  for (const id of ['autoLabel', 'nextCandidate', 'acceptCandidate', 'rejectCandidate', 'save', 'apply',
    'importPrices', 'importJson', 'export', 'reload', 'importMap', 'stepMap', 'stepReview', 'stepDiagram', 'addManualStation']) {
    $(id).disabled = busy || !data;
  }
  $('undo').disabled = busy || !undoStack.length;
  $('redo').disabled = busy || !redoStack.length;
  $('delete').disabled = busy || !(selected || edge);

  // Check & Apply button is ALWAYS enabled (only the apply button inside preflight dialog is blocked)
  if (latestPreflight && !latestPreflight.can_apply) {
    $('apply').textContent = `检查并应用（${latestPreflight.blockers.length} 项阻塞）`;
  } else {
    $('apply').textContent = '检查并应用';
  }

  // Step panels visibility
  $('nodePanel').hidden = step !== 'map';
  $('reviewPanel').hidden = step !== 'review';
  $('diagramPanel').hidden = step !== 'diagram';
  $('libraryTitle').textContent = step === 'map' ? '① 标注站点' : step === 'review' ? '② 核对连接队列' : '③ 简图与检查';
  $('addManualStation').hidden = step === 'diagram';

  // Step-scoped canvas tools
  $('connectGroup').hidden = step === 'map';
  $('reviewTools').hidden = step !== 'review';
  $('resetLayout').hidden = step !== 'diagram' || !data?.base_map;
  $('startConnection').hidden = step === 'map';

  for (const [id, value] of [['stepMap', 'map'], ['stepReview', 'review'], ['stepDiagram', 'diagram']]) {
    $(id).setAttribute('aria-pressed', String(step === value));
  }
  $('selectMode').setAttribute('aria-pressed', String(mode !== 'connect'));
  $('connectMode').setAttribute('aria-pressed', String(mode === 'connect'));
  $('cancelMode').disabled = mode !== 'connect';

  const current = node(selected);
  const currentEdge = data?.edges.find(e => key(e) === edge) || null;
  const edgeCheck = currentEdge ? evaluateConnection(currentEdge.a, currentEdge.b, currentEdge.kind, Boolean(currentEdge.station_verified), key(currentEdge)) : null;

  $('confirmNextEdge').disabled = busy || !currentEdge || !edgeCheck?.canConfirm;
  $('skipEdge').disabled = busy || !currentEdge;
  $('reviewEdge').disabled = busy || !currentEdge || !edgeCheck?.canConfirm;
  $('verifyTransformerBtn').hidden = !(currentEdge && edgeCheck?.needsStationVerification);
  $('verifyTransformerBtn').disabled = busy;
  for (const id of ['updateNode', 'updateEdge', 'unreviewEdge', 'resetLayout', 'generateDiagramBtn', 'openPreflightFromDiagram']) {
    if ($(id)) $(id).disabled = busy || !data;
  }

  $('place').hidden = Boolean(data?.base_map);
  $('place').disabled = busy || !data || !data.nodes.some(n => (checked.has(n.id) || n.id === selected) && !n.anchor);
  $('cleanMissing').disabled = busy || !data?.nodes.some(n => !n.present);
  $('comparePrices').disabled = busy || !current || !data.nodes.some(n => n.station === current.station && n.voltage === current.voltage && n.curve.length);
  $('locate').disabled = !anchor(current) && !data?.edges.some(e => key(e) === edge && anchor(node(e.a)) && anchor(node(e.b)));
  $('startConnection').disabled = busy || !anchor(current);
  $('skip').disabled = busy || !current;
  $('clearMark').disabled = busy || !current?.map_anchor;

  // Prelabel controls
  $('autoLabel').disabled = busy || !data?.base_map || Boolean(activePrelabelTask);
  $('nextCandidate').disabled = busy || !data?.nodes.some(n => n.present && n.map_candidate && !n.map_anchor);
  const hcGroups = data ? eligibleHighConfidenceGroupsInFilter() : [];
  $('batchConfirm').hidden = hcGroups.length === 0;
  $('batchConfirm').disabled = busy || hcGroups.length === 0;
  $('batchConfirm').textContent = `批量确认高可信站点（${hcGroups.length}）`;

  if (data) {
    const protectedSet = new Set(data.nodes.filter(n => n.map_anchor || n.map_candidate).map(groupKey));
    const eligibleCount = new Set(data.nodes.filter(n => n.present && (n.voltage === 500 || n.voltage === 220) && !protectedSet.has(groupKey(n))).map(groupKey)).size;
    const scopeVal = $('prelabelScope').value;
    const targetCount = scopeVal === 'all' ? eligibleCount : Math.min(Number(scopeVal), eligibleCount);
    const providerLabel = $('visionProvider').selectedOptions[0]?.textContent || '';
    $('prelabelMeta').textContent = `当前可初标 ${eligibleCount} 组，本次将处理 ${targetCount} 组 · 视觉：${providerLabel}`;
  }
  $('returnPreflight').hidden = !returnToPreflightAfterLocate;
  renderModeBanner();
}

function renderList(scrollToActive = false) {
  const list = $('nodeList');
  const prevScroll = list.scrollTop;
  list.replaceChildren();
  const items = filteredNodes();
  $('listCounts').textContent = `匹配 ${items.length} 项`;
  for (const voltage of [500, 220, null]) {
    const values = items.filter(n => n.voltage === voltage);
    if (!values.length) continue;
    const group = document.createElement('details');
    group.open = true;
    const title = document.createElement('summary');
    title.textContent = `${voltage ? voltage + 'kV' : '电压待确认'}（${values.length}）`;
    group.append(title);
    for (const n of values) {
      const row = document.createElement('div');
      row.className = 'nodeRow' + (selected === n.id ? ' active' : '') + (!n.present ? ' missing' : '');
      const check = document.createElement('input');
      check.type = 'checkbox';
      check.hidden = Boolean(data.base_map);
      check.checked = checked.has(n.id);
      check.setAttribute('aria-label', '勾选' + n.name);
      check.onchange = () => { check.checked ? checked.add(n.id) : checked.delete(n.id); renderButtons(); };

      const tags = [];
      if (n.manual) tags.push('[手工站]');
      if (n.pending) tags.push('[待对应]');
      if (data.base_map) {
        if (n.map_anchor) tags.push('[已标注]');
        else if (n.map_candidate) tags.push(n.map_candidate.grade === 'high_confidence' ? '[高可信初标]' : '[待复核]');
        else tags.push('[未标注]');
      } else if (!n.anchor) {
        tags.push('[未入图]');
      }
      const b = button(`${label(n)} ${tags.join(' ')}`.trim(), () => chooseNode(n.id, false, true));
      b.dataset.nodeId = n.id;
      b.ondblclick = locateSelection;
      row.append(check, b);
      group.append(row);
    }
    list.append(group);
  }
  list.scrollTop = prevScroll;
  if (scrollToActive && selected) {
    list.querySelector(`button[data-node-id="${selected}"]`)?.scrollIntoView({block: 'nearest'});
  }
}

function getReviewBuckets() {
  const buckets = {pending: [], reviewed: [], abnormal: [], skipped: []};
  if (!data) return buckets;
  const sorted = [...data.edges].sort((x, y) => {
    const ax = node(x.a)?.name || '', bx = node(x.b)?.name || '';
    const ay = node(y.a)?.name || '', by = node(y.b)?.name || '';
    return `${ax}-${bx}`.localeCompare(`${ay}-${by}`, 'zh-CN');
  });
  for (const e of sorted) {
    const info = classifyReviewEdge(e);
    buckets[info.bucket].push({edge: e, info});
  }
  return buckets;
}

function renderReviewList(scrollToActive = false) {
  const list = $('reviewList');
  const prevScroll = list.scrollTop;
  list.replaceChildren();
  const buckets = getReviewBuckets();
  $('tabCountPending').textContent = String(buckets.pending.length);
  $('tabCountReviewed').textContent = String(buckets.reviewed.length);
  $('tabCountAbnormal').textContent = String(buckets.abnormal.length);
  $('tabCountSkipped').textContent = String(buckets.skipped.length);

  for (const btn of document.querySelectorAll('.tabBtn')) {
    btn.setAttribute('aria-pressed', String(btn.dataset.reviewTab === reviewTab));
  }

  const query = $('reviewSearch').value.trim().toLowerCase();
  const currentItems = buckets[reviewTab].filter(({edge: e}) => {
    if (!query) return true;
    const a = node(e.a), b = node(e.b);
    return (`${a?.name || ''} ${b?.name || ''}`).toLowerCase().includes(query);
  });

  // Queue exhausted banner when pending tab is empty
  const missingAnchorCount = buckets.pending.filter(({info}) => info.check.code === 'missing_anchor').length;
  if (reviewTab === 'pending' && buckets.pending.length === 0 && (buckets.skipped.length > 0 || buckets.abnormal.length > 0)) {
    $('reviewQueueBanner').hidden = false;
    $('reviewQueueSummaryText').textContent = `当前待核对队列已清空：已确认 ${buckets.reviewed.length} 条 · 已跳过 ${buckets.skipped.length} 条 · 异常 ${buckets.abnormal.length} 条`;
  } else if (reviewTab === 'pending' && buckets.pending.length === 0) {
    $('reviewQueueBanner').hidden = false;
    $('reviewQueueSummaryText').textContent = `全部可核对连接已完成（已确认 ${buckets.reviewed.length} 条）。`;
  } else {
    $('reviewQueueBanner').hidden = true;
  }

  for (const {edge: e, info} of currentItems) {
    const ek = key(e);
    const a = node(e.a), b = node(e.b);
    const row = document.createElement('div');
    row.className = 'edgeRow' + (edge === ek ? ' active' : '');
    const kindTag = e.kind === 'transformer' ? ' [变]' : '';
    const extra = info.check.code === 'missing_anchor' ? ' [缺标]' : (info.bucket === 'abnormal' ? ` [${info.reason}]` : '');
    const mainBtn = button(`${a?.name || '?'} — ${b?.name || '?'}${kindTag}${extra}`, () => chooseEdge(ek, true), 'edgeRowMain');
    mainBtn.dataset.edgeKey = ek;
    mainBtn.ondblclick = locateSelection;
    row.append(mainBtn);
    if (info.check.code === 'missing_anchor' && info.check.missingAnchorIds?.length) {
      const targetId = info.check.missingAnchorIds[0];
      const goMark = button('去标注', () => {
        step = 'map';
        $('filter').value = 'unmarked';
        chooseNode(targetId, false, true);
        mode = 'mark';
        render();
        notice(`请先在底图上标注「${label(node(targetId))}」，完成后返回核对连接。`);
      }, 'miniBtn');
      row.append(goMark);
    }
    list.append(row);
  }
  list.scrollTop = prevScroll;
  if (scrollToActive && edge) {
    list.querySelector(`button[data-edge-key="${edge}"]`)?.scrollIntoView({block: 'nearest'});
  }
}

function renderDiagramPanel() {
  const box = $('diagramSummaryBox');
  const issueList = $('diagramIssueList');
  issueList.replaceChildren();
  if (!data) return;
  const statusText = data.base_map
    ? (data.schematic_generated ? '简图已与当前底图标注同步' : '底图标注或连接已修改，请重新生成简图')
    : '当前为无底图简图模式';
  box.textContent = statusText;
  if (latestPreflight) {
    const info = latestPreflight.info;
    box.innerHTML = `<strong>${statusText}</strong><br>进入拓扑 ${info.topology_edges} 条 · 可计算 ${info.calculable_edges} 条 · 缺价跳过 ${info.skipped_edges} 条 · 阻塞 ${latestPreflight.blockers.length} 项`;
    for (const blk of latestPreflight.blockers) {
      const div = document.createElement('div');
      div.className = 'pfGroup blocker';
      div.textContent = `⛔ ${blk.title}：${blk.detail}`;
      issueList.append(div);
    }
  }
}

function inspector() {
  const n = node(selected), e = data.edges.find(item => key(item) === edge);
  $('nodeForm').hidden = !n;
  $('edgeForm').hidden = !e;
  $('selection').textContent = n ? label(n) : e ? `${label(node(e.a))} ↔ ${label(node(e.b))}` : '选择节点或线路';

  if (n) {
    const chips = $('nodeMeta');
    chips.replaceChildren();
    const addChip = (text, cls = '') => {
      const s = document.createElement('span');
      s.className = 'tagPill' + (cls ? ' ' + cls : '');
      s.textContent = text;
      chips.append(s);
    };
    addChip(n.manual ? '来源：手工中转站' : '来源：电价表导入', n.manual ? 'warn' : '');
    if (n.manual && !n.curve.length) addChip('无电价（不计价差）', 'warn');
    else if (n.curve.length) addChip('已有电价曲线', 'ok');
    if (n.diagram_manual) addChip('简图手动布局');
    if (step === 'diagram' && n.anchor) addChip(`简图 (${Math.round(n.anchor.x)}, ${Math.round(n.anchor.y)})`);

    $('candidateForm').hidden = !(step === 'map' && n.map_candidate && !n.map_anchor);
    if (n.map_candidate) {
      const c = n.map_candidate;
      const gradeMap = {
        high_confidence: '高可信（支持批量确认）',
        review_required: '需复核（逐站人工快审）',
        conflict: '存在冲突（需人工核实）',
        unmatched: '未识别',
      };
      $('candidateGrade').textContent = `分级：${gradeMap[c.grade] || '需复核（旧候选）'}${c.grade_reason ? ' · ' + c.grade_reason : ''}`;
      $('candidateInfo').textContent = `OCR：${c.text} · ${c.ocr_engine} · 视觉复核：${c.vision_status}${c.warning ? ' · ' + c.warning : ''}`;
    }

    $('name').value = n.name;
    $('city').value = n.city || '';
    $('voltage').value = n.voltage || '';
    $('connections').replaceChildren();
    for (const item of data.edges.filter(ed => ed.a === n.id || ed.b === n.id)) {
      const other = node(item.a === n.id ? item.b : item.a);
      $('connections').append(button(
        label(other) + (item.kind === 'transformer' ? ' [变]' : '') + (data.base_map ? (item.reviewed ? ' · 已确认' : ' · 待核对') : ''),
        () => chooseEdge(key(item), true)
      ));
    }
    $('variant').hidden = !(n.present && n.pending);
    $('oldNode').replaceChildren();
    for (const old of data.nodes.filter(o => (!o.present || o.manual) && o.id !== n.id
      && o.station === n.station && (o.source_voltage ?? o.voltage) === (n.source_voltage ?? n.voltage))) {
      const option = document.createElement('option');
      option.value = old.id;
      option.textContent = label(old) + (old.manual ? ' [手工站]' : ' [缺失]');
      $('oldNode').append(option);
    }
    $('resolveOld').disabled = !$('oldNode').options.length;
  }

  if (e) {
    const a = node(e.a), b = node(e.b);
    const check = evaluateConnection(e.a, e.b, e.kind, Boolean(e.station_verified), key(e));
    $('edgeEndpoints').innerHTML = `<strong>起点：</strong>${label(a)}<br><strong>终点：</strong>${label(b)}<br><strong>类型：</strong>${e.kind === 'transformer' ? '站内变压器' : '站间线路'}`;
    $('edgeKind').value = e.kind;
    $('edgeReviewStatus').textContent = e.reviewed ? '✅ 已核对确认' : '⏳ 待核对（确认后才会进入简图）';
    $('edgeValidationHint').textContent = check.reason;
    $('reviewEdge').hidden = !data.base_map;
    $('unreviewEdge').hidden = !data.base_map || !e.reviewed;
  }
}

function render(scrollToActive = false) {
  renderSaveState();
  if (!data) return;
  ensureDataIndex(true);
  document.querySelector('main').classList.toggle('hasSelection', Boolean(node(selected) || edge));
  $('mapEmpty').hidden = step === 'diagram' || Boolean(data.base_map);
  updateBasemap();
  if (step === 'map') renderList(scrollToActive);
  else if (step === 'review') renderReviewList(scrollToActive);
  else renderDiagramPanel();
  inspector();
  renderButtons();
  draw();

  const stations = new Map(data.nodes.filter(n => n.present).map(n => [groupKey(n), n]));
  const markedCount = [...stations.values()].filter(n => !unmarked(n)).length;
  const candCount = [...stations.values()].filter(n => n.map_candidate && !n.map_anchor).length;
  const reviewedCount = data.edges.filter(e => e.reviewed).length;
  const abnormalCount = getReviewBuckets().abnormal.length;
  $('progress').textContent = data.base_map
    ? `标注 ${markedCount}/${stations.size} · 初标 ${candCount} · 核对 ${reviewedCount}/${data.edges.length}`
    : '已有简图 · 导入底图可标注';
  const countV = v => data.nodes.filter(n => n.voltage === v && n.present).length;
  $('summary').textContent = `${dirty ? '未保存 · ' : ''}${data.source} | 500kV ${countV(500)} · 220kV ${countV(220)} · 待确认 ${countV(null)} · 手工站 ${data.nodes.filter(n => n.manual).length} · 异常连接 ${abnormalCount} · 总连接 ${data.edges.length}`;
}

/* ---------- Canvas Drawing & Lightweight Preview Layer ---------- */
function drawPreview() {
  const layer = $('preview');
  layer.replaceChildren();
  if (!data || spacePanPrevMode) return;
  const k = renderScale || view.k;
  const size = step === 'diagram' ? k / fitScale : Math.max(.7, Math.min(1.4, k / fitScale));

  if (mode === 'mark' && selected && node(selected) && pointerWorld) {
    const sx = pointerWorld.x * k, sy = pointerWorld.y * k;
    layer.append(sEl('circle', {cx: sx, cy: sy, r: 9 * size, fill: 'none', stroke: '#176dc4', 'stroke-width': 2 * size, 'pointer-events': 'none'}));
    const txt = sEl('text', {x: sx + 14 * size, y: sy - 10 * size, class: 'previewLabel'});
    txt.textContent = node(selected).name;
    layer.append(txt);
    return;
  }

  if (mode === 'connect' && source && node(source) && anchor(node(source))) {
    const a = node(source), pa = anchor(a);
    let tx, ty, previewClass = 'preview', hint = '';
    if (snappedTargetId && node(snappedTargetId) && anchor(node(snappedTargetId))) {
      const b = node(snappedTargetId), pb = anchor(b);
      tx = pb.x * k; ty = pb.y * k;
      const check = evaluateConnection(source, snappedTargetId);
      if (!check.ok || check.code === 'duplicate' || check.code === 'same_station_variant' || check.code === 'unknown_voltage') {
        previewClass = 'preview invalid';
      }
      hint = check.canConfirm ? `✓ ${check.kind === 'transformer' ? '站内变压器' : '站间线路'}` : (check.needsStationVerification ? '⚠ 需核实同站' : `✕ ${check.reason}`);
    } else if (pointerWorld) {
      tx = pointerWorld.x * k; ty = pointerWorld.y * k;
    } else {
      return;
    }
    layer.append(sEl('line', {x1: pa.x * k, y1: pa.y * k, x2: tx, y2: ty, class: previewClass, 'stroke-width': 3 * size}));
    if (hint) {
      const txt = sEl('text', {x: (pa.x * k + tx) / 2, y: (pa.y * k + ty) / 2 - 10, class: 'previewLabel'});
      txt.textContent = hint;
      layer.append(txt);
    }
  }
}

function showHoverCard(html, screenPt) {
  const card = $('hoverCard');
  card.innerHTML = html;
  card.hidden = false;
  const pad = 14;
  const maxX = Math.max(8, $('drawing').clientWidth - 290);
  const maxY = Math.max(8, $('drawing').clientHeight - 130);
  card.style.left = Math.min(maxX, screenPt.x + pad) + 'px';
  card.style.top = Math.min(maxY, screenPt.y + pad + 72) + 'px';
}

function hideHoverCard() {
  $('hoverCard').hidden = true;
}

function draw() {
  if (!data) return;
  clearTimeout(refineTimer);
  refineTimer = null;
  ensureDataIndex();

  const focused = document.activeElement?.getAttribute('data-node');
  const focusedEdge = document.activeElement?.getAttribute('data-edge');
  renderScale = view.k || .12;
  const k = renderScale;
  const size = step === 'diagram' ? k / fitScale : Math.max(.7, Math.min(1.4, k / fitScale));
  const radius = 8 * size, font = 17 * size, gap = 13 * size;

  const image = $('baseImage');
  image.setAttribute('width', dimensions().width * k);
  image.setAttribute('height', dimensions().height * k);
  image.style.display = step !== 'diagram' && data.base_map ? '' : 'none';
  $('view').setAttribute('transform', `translate(${view.x} ${view.y})`);
  svg.dataset.viewScale = k;
  $('zoomValue').textContent = Math.round(k / fitScale * 100) + '%';

  nodeDomMap.clear();
  edgeDomMap.clear();

  const activeEdgeObj = edge ? edgeMap.get(edge) || null : null;
  const scopeMode = $('edgeScope').value; // 'all' | 'pending' | 'related'
  const focusEndpoints = new Set([selected, source, activeEdgeObj?.a, activeEdgeObj?.b].filter(Boolean));
  const showEdges = !((step !== 'diagram' && !data.base_map) || (data.base_map && step === 'map'));
  const edgeFrag = document.createDocumentFragment();

  if (showEdges) {
    for (const e of data.edges) {
      if (data.base_map && step === 'diagram' && !e.reviewed) continue;
      const ek = key(e);
      if (step === 'review') {
        if (scopeMode === 'pending' && e.reviewed && ek !== edge) continue;
        if (scopeMode === 'related' && ek !== edge && !focusEndpoints.has(e.a) && !focusEndpoints.has(e.b)) continue;
      }
      const a = node(e.a), b = node(e.b);
      if (!visible(a) || !visible(b)) continue;
      const pa = anchor(a), pb = anchor(b);

      const isActive = edge === ek;
      const isNeighbor = !isActive && (focusEndpoints.has(e.a) || focusEndpoints.has(e.b));
      const isDimmed = step === 'review' && focusEndpoints.size > 0 && !isActive && !isNeighbor;
      const check = classifyReviewEdge(e);
      const cls = 'edge'
        + (isActive ? ' active' : '')
        + (isNeighbor ? ' neighbor' : '')
        + (isDimmed ? ' dimmed' : '')
        + (hoveredEdgeKey === ek ? ' hovered' : '')
        + (e.kind === 'transformer' ? ' transformer' : '')
        + (data.base_map && !e.reviewed ? ' unreviewed' : '')
        + (check.bucket === 'abnormal' ? ' abnormal' : '');

      const group = sEl('g', {'data-edge': ek, tabindex: 0, role: 'button', 'aria-label': `线路：${label(a)} — ${label(b)}`});
      const attrs = {x1: pa.x * k, y1: pa.y * k, x2: pb.x * k, y2: pb.y * k};
      const hitLine = sEl('line', {...attrs, class: 'edgeHit'});
      const mainLine = sEl('line', {...attrs, 'stroke-width': (isActive ? 3.5 : isNeighbor ? 2.6 : 2) * size, class: cls});
      group.append(hitLine, mainLine);
      edgeDomMap.set(ek, {g: group, hitLine, mainLine, a: e.a, b: e.b});
      edgeFrag.append(group);
    }
  }
  $('edges').replaceChildren(edgeFrag);

  let values = step !== 'diagram' && !data.base_map ? [] : data.nodes.filter(visible);
  if (step !== 'diagram' && data.base_map) {
    const groups = new Map();
    for (const n of values) {
      const gk = groupKey(n);
      if (!groups.has(gk) || n.id === selected) groups.set(gk, n);
    }
    values = [...groups.values()];
  }
  const activeSet = new Set([selected, source, pendingConnect?.b, activeEdgeObj?.a, activeEdgeObj?.b].filter(Boolean));
  const viewW = svg.clientWidth, viewH = svg.clientHeight;
  const placed = [];
  const inViewIds = new Set();
  for (const n of values) {
    const an = anchor(n);
    const sx = an.x * k + view.x, sy = an.y * k + view.y;
    if (sx >= -120 && sx <= viewW + 120 && sy >= -60 && sy <= viewH + 60) {
      inViewIds.add(n.id);
      placed.push({id: n.id, box: [sx - radius - 2, sy - radius - 2, sx + radius + 2, sy + radius + 2]});
    }
  }
  const occupied = [];
  values.sort((a, b) => Number(!activeSet.has(a.id)) - Number(!activeSet.has(b.id)));

  const nodeFrag = document.createDocumentFragment();
  for (const n of values) {
    const an = anchor(n);
    const cx = an.x * k, cy = an.y * k;
    const isCand = step === 'map' && !n.map_anchor && Boolean(n.map_candidate);
    const fill = isCand ? '#d99a32' : !n.present ? '#aebac4' : n.manual ? '#5a67d8' : n.pending ? '#d99a32' : n.voltage === 500 ? '#b54b6c' : '#268c82';
    const g = sEl('g', {
      class: 'node' + (isCand ? ' candidate' : '') + (n.manual ? ' manual' : '') + (activeSet.has(n.id) ? ' active' : '') + (hoveredNodeId === n.id ? ' hovered' : ''),
      'data-node': n.id, tabindex: 0, role: 'button', 'aria-label': label(n),
    });
    const circle = sEl('circle', {cx, cy, r: radius, fill, stroke: 'white', 'stroke-width': 2 * size});
    g.append(circle);

    let textEl = null, textOffsetX = 0, textOffsetY = 0;
    if (inViewIds.has(n.id)) {
      const variants = (groupVariants.get(groupKey(n)) || []).filter(o => o.present);
      const textName = n.name + (step === 'diagram' && variants.length > 1 ? `〔${variants.indexOf(n) + 1}〕` : '');
      const x = cx + view.x, y = cy + view.y;
      const w = measureTextWidth(textName) * size, h = 21 * size;
      const candidates = [
        [x + gap, y - h - 3 * size, x + gap + w, y - 3 * size],
        [x + gap, y + 5 * size, x + gap + w, y + 5 * size + h],
        [x - gap - w, y - h - 3 * size, x - gap, y - 3 * size],
        [x - gap - w, y + 5 * size, x - gap, y + 5 * size + h],
      ];
      const box = candidates.find(b => b[0] > 2 && b[2] < viewW - 2 && b[1] > 2 && b[3] < viewH - 2
        && !occupied.some(o => overlaps(b, o)) && !placed.some(o => o.id !== n.id && overlaps(b, o.box)));
      if (box) {
        occupied.push(box);
        const tx = box[0] - view.x, ty = box[1] + font - view.y;
        textEl = sEl('text', {x: tx, y: ty, 'font-size': font, 'stroke-width': 4 * size});
        textEl.textContent = textName;
        textOffsetX = tx - cx;
        textOffsetY = ty - cy;
        g.append(textEl);
      }
    }

    nodeDomMap.set(n.id, {g, circle, text: textEl, textOffsetX, textOffsetY});
    nodeFrag.append(g);
  }
  $('nodes').replaceChildren(nodeFrag);

  if (focused) nodeDomMap.get(focused)?.g.focus({preventScroll: true});
  if (focusedEdge) edgeDomMap.get(focusedEdge)?.g.focus({preventScroll: true});
  drawPreview();
}

/* ---------- Delegated Canvas Listeners (bound once, zero per-node listener overhead) ---------- */
$('edges').addEventListener('pointerdown', event => {
  if (spacePanPrevMode || !data) return;
  const g = event.target.closest('g[data-edge]');
  if (!g) return;
  event.stopPropagation();
  if (mode === 'select') chooseEdge(g.dataset.edge, false);
});
$('edges').addEventListener('pointerover', event => {
  if (!data || drag) return;
  const g = event.target.closest('g[data-edge]');
  if (!g) return;
  const ek = g.dataset.edge;
  if (hoveredEdgeKey === ek) return;
  if (hoveredEdgeKey) edgeDomMap.get(hoveredEdgeKey)?.mainLine.classList.remove('hovered');
  hoveredEdgeKey = ek;
  edgeDomMap.get(ek)?.mainLine.classList.add('hovered');
  const e = edgeMap.get(ek);
  if (!e) return;
  const a = node(e.a), b = node(e.b);
  const check = classifyReviewEdge(e);
  showHoverCard(`<strong>${a?.name || '?'} — ${b?.name || '?'}</strong>类型：${e.kind === 'transformer' ? '站内变压器' : '站间线路'}<br>状态：${e.reviewed ? '已确认' : check.reason}`, point(event));
});
$('edges').addEventListener('pointerout', event => {
  const g = event.target.closest('g[data-edge]');
  if (!g || g.contains(event.relatedTarget)) return;
  const ek = g.dataset.edge;
  if (hoveredEdgeKey === ek) {
    edgeDomMap.get(ek)?.mainLine.classList.remove('hovered');
    hoveredEdgeKey = null;
    hideHoverCard();
  }
});
$('edges').addEventListener('keydown', event => {
  const g = event.target.closest('g[data-edge]');
  if (!g) return;
  if (event.key === 'Enter' || event.key === ' ') {
    event.preventDefault();
    const ek = g.dataset.edge;
    chooseEdge(ek, false);
    edgeDomMap.get(ek)?.g.focus({preventScroll: true});
  }
});

$('nodes').addEventListener('pointerdown', event => {
  if (spacePanPrevMode || !data) return;
  const g = event.target.closest('g[data-node]');
  if (!g) return;
  event.stopPropagation();
  if (busy) return;
  const id = g.getAttribute('data-node');
  const n = node(id);
  if (!n) return;
  const p = point(event);
  chooseNode(id, true, false);
  if (mode === 'select') {
    drag = {type: 'node', id, start: p, before: clone(anchor(n)), moved: false};
    svg.setPointerCapture(event.pointerId);
  }
});
$('nodes').addEventListener('pointerover', event => {
  if (!data || drag) return;
  const g = event.target.closest('g[data-node]');
  if (!g) return;
  const id = g.getAttribute('data-node');
  if (hoveredNodeId === id) return;
  if (hoveredNodeId) nodeDomMap.get(hoveredNodeId)?.g.classList.remove('hovered');
  hoveredNodeId = id;
  g.classList.add('hovered');
  const n = node(id);
  if (!n) return;
  const deg = nodeDegree.get(id) || 0;
  const st = n.manual ? '手工中转站' : (n.present ? (n.pending ? '多价格待对应' : '正常') : '本次缺失');
  showHoverCard(`<strong>${n.name}</strong>${n.voltage ? n.voltage + 'kV' : '电压待确认'}${n.city ? ' · ' + n.city : ''}<br>状态：${st} · 相邻线路 ${deg} 条`, point(event));
});
$('nodes').addEventListener('pointerout', event => {
  const g = event.target.closest('g[data-node]');
  if (!g || g.contains(event.relatedTarget)) return;
  const id = g.getAttribute('data-node');
  if (hoveredNodeId === id) {
    g.classList.remove('hovered');
    hoveredNodeId = null;
    hideHoverCard();
  }
});
$('nodes').addEventListener('keydown', event => {
  const g = event.target.closest('g[data-node]');
  if (!g) return;
  if (event.key === 'Enter') {
    event.preventDefault();
    chooseNode(g.getAttribute('data-node'), true, false);
  }
});

/* ---------- Core User Actions: Select, Connect, One-Click Review ---------- */
function cancelConnect(silent = false) {
  if ($('connectionDialog').open) $('connectionDialog').close();
  mode = 'select';
  source = null;
  pendingConnect = null;
  snappedTargetId = null;
  renderButtons();
  drawPreview();
  if (!silent) notice('已退出连线模式，未确认的连接不会保存。');
}

async function createConnectionBetween(aId, bId, confirmedSameStation = false) {
  const check = evaluateConnection(aId, bId, null, confirmedSameStation);
  if (check.code === 'duplicate') {
    edge = check.existingEdge;
    selected = null;
    render(true);
    ensureVisible([anchor(node(aId)), anchor(node(bId))].filter(Boolean));
    notice(check.reason, 'warning');
    return false;
  }
  if (!check.ok) {
    notice(check.reason, 'error');
    return false;
  }
  if (check.needsStationVerification) {
    pendingConnect = {a: aId, b: bId};
    $('connectionTitle').textContent = '核实跨电压连接';
    $('connectionFrom').textContent = '起点：' + label(node(aId));
    $('connectionTo').textContent = '终点：' + label(node(bId));
    $('connectionHint').textContent = check.reason;
    $('confirmSameStationCheck').checked = false;
    $('confirmConnection').disabled = true;
    $('connectionDialog').showModal();
    return false;
  }
  const style = $('connectStyle').value;
  const newEdgeKey = [aId, bId].sort().join('|');
  const ok = await transaction(d => {
    d.edges.push({
      a: aId,
      b: bId,
      kind: check.kind,
      group: '人工编辑',
      reviewed: true,
      ...(check.kind === 'transformer' && confirmedSameStation ? {station_verified: true} : {}),
    });
    if (d.base_map) d.schematic_generated = false;
  }, () => {
    if (style === 'chain') {
      source = bId;
      selected = bId;
      edge = null;
    } else if (style === 'hub') {
      source = aId;
      selected = aId;
      edge = null;
    } else {
      mode = 'select';
      source = null;
      edge = newEdgeKey;
      selected = null;
    }
  });
  if (ok) {
    const suffix = style === 'chain' ? `（链式模式：已切换到新起点 ${node(bId).name}）`
      : style === 'hub' ? `（固定起点：保持 ${node(aId).name}）` : '';
    notice(`已创建并确认${check.kind === 'transformer' ? '站内变压器' : '站间线路'}：${node(aId).name} — ${node(bId).name}${suffix}`, 'success');
  }
  return ok;
}

function chooseNode(id, fromCanvas = false, fromList = false) {
  const n = node(id);
  if (!n) return;
  if (mode === 'connect') {
    for (const v of [n, node(source)].filter(Boolean)) {
      $(v.voltage === 500 ? 'v500' : v.voltage === 220 ? 'v220' : 'vNone').checked = true;
    }
    if (!anchor(n)) {
      notice('该站点尚未标注坐标，无法作为连线端点。', 'warning');
      return;
    }
    if (!source) {
      source = id;
      selected = id;
      edge = null;
      render();
      if (fromList) ensureVisible([anchor(n)]);
      notice(`起点：${label(n)}；请点击终点节点。`);
      return;
    }
    if (source === id) {
      notice('不能将站点连接到自身。', 'warning');
      return;
    }
    createConnectionBetween(source, id, false);
    return;
  }
  selected = id;
  edge = null;
  if (step === 'map') mode = fromCanvas ? 'select' : 'mark';
  render();
  if (fromList && anchor(n)) ensureVisible([anchor(n)]);
  if (step === 'map') {
    notice(`已选 ${label(n)}；${mode === 'mark' ? '在底图点一下落点，拖动空白仍可平移。' : '可拖动圆点调整位置。'}`);
  }
}

function chooseEdge(value, fromList = false) {
  if (mode === 'connect') {
    notice('当前在连线模式，请选节点作为终点，或按 Esc 退出连线。', 'warning');
    return;
  }
  if (step === 'map') step = 'review';
  edge = value;
  selected = null;
  mode = 'select';
  render(fromList);
  const e = data.edges.find(item => key(item) === value);
  if (e && fromList) {
    const pts = [anchor(node(e.a)), anchor(node(e.b))].filter(Boolean);
    if (pts.length) ensureVisible(pts);
  }
}

function nextPendingEdgeKey(afterKey = null) {
  const buckets = getReviewBuckets();
  const reviewable = buckets.pending.filter(({info}) => info.check.canConfirm);
  if (!reviewable.length) return null;
  if (!afterKey) return key(reviewable[0].edge);
  const idx = reviewable.findIndex(({edge: e}) => key(e) === afterKey);
  if (idx >= 0 && idx + 1 < reviewable.length) return key(reviewable[idx + 1].edge);
  return key(reviewable[0].edge);
}

async function confirmCurrentEdgeAndNext() {
  if (busy || !edge) return;
  const currentEdge = data.edges.find(e => key(e) === edge);
  if (!currentEdge) return;
  const check = evaluateConnection(currentEdge.a, currentEdge.b, currentEdge.kind, Boolean(currentEdge.station_verified), edge);
  if (!check.canConfirm) {
    notice(check.reason, 'error');
    return;
  }
  const ek = edge;
  const nextKey = nextPendingEdgeKey(ek);
  const ok = await transaction(d => {
    const target = d.edges.find(e => key(e) === ek);
    if (target) {
      target.reviewed = true;
      target.kind = check.kind;
    }
    if (d.base_map) d.schematic_generated = false;
  }, () => {
    skippedEdges.delete(ek);
    if (nextKey && nextKey !== ek) {
      edge = nextKey;
      selected = null;
    } else {
      const remaining = nextPendingEdgeKey(null);
      edge = remaining;
      selected = null;
    }
  });
  if (ok) {
    if (edge) {
      const e = data.edges.find(item => key(item) === edge);
      if (e) ensureVisible([anchor(node(e.a)), anchor(node(e.b))].filter(Boolean));
      render(true);
      notice('已确认连接并定位下一条待核对线路。', 'success');
    } else {
      render();
      const b = getReviewBuckets();
      notice(`本轮可核对队列已完成：已确认 ${b.reviewed.length}，已跳过 ${b.skipped.length}，异常 ${b.abnormal.length}。`, 'success');
    }
  }
}

function skipCurrentEdge() {
  if (!edge) return;
  skippedEdges.add(edge);
  const nextKey = nextPendingEdgeKey(edge);
  edge = nextKey;
  selected = null;
  render(true);
  if (edge) {
    const e = data.edges.find(item => key(item) === edge);
    if (e) ensureVisible([anchor(node(e.a)), anchor(node(e.b))].filter(Boolean));
    notice('已跳过本条（保留待核对状态），已定位下一条。');
  } else {
    notice('待核对队列已耗尽，可点击“已跳过”或“查看剩余”回看。');
  }
}

async function commitNode() {
  const n = node(selected);
  if (!n) return true;
  const patch = {
    name: $('name').value.trim(),
    city: $('city').value.trim(),
    voltage: $('voltage').value ? Number($('voltage').value) : null,
  };
  if (Object.entries(patch).every(([k, v]) => n[k] === v)) return true;
  return transaction(d => {
    const target = d.nodes.find(o => o.id === n.id);
    if (!('source_voltage' in target)) target.source_voltage = target.voltage;
    const voltageChanged = target.voltage !== patch.voltage;
    Object.assign(target, patch, {voltage_override: patch.voltage});
    if (voltageChanged) {
      for (const e of d.edges) {
        if (e.a === target.id || e.b === target.id) {
          const other = d.nodes.find(o => o.id === (e.a === target.id ? e.b : e.a));
          if (target.voltage !== other.voltage && e.kind === 'line') {
            e.kind = 'transformer';
            e.station_verified = false;
          }
          e.reviewed = false;
        }
      }
    }
    if (d.base_map) d.schematic_generated = false;
  });
}

/* ---------- Preflight & Apply ---------- */
async function openPreflight() {
  if (busy || !data) return;
  if (!await commitNode()) return;
  busy = true;
  renderButtons();
  try {
    latestPreflight = await api('preflight', {data});
    renderPreflightDialog(latestPreflight);
    $('preflightDialog').showModal();
  } catch (err) {
    notice('预检失败：' + err.message, 'error');
  } finally {
    busy = false;
    renderButtons();
  }
}

function renderPreflightDialog(pf) {
  const info = pf.info;
  $('preflightSummary').innerHTML = `
    <div class="pfStat"><strong>${info.eligible_nodes}</strong><span>有效 500kV 节点</span></div>
    <div class="pfStat"><strong>${info.topology_edges}</strong><span>进入拓扑线路</span></div>
    <div class="pfStat"><strong>${info.calculable_edges}</strong><span>可计算价差线路</span></div>
    <div class="pfStat"><strong>${info.skipped_edges}</strong><span>缺价跳过线路</span></div>
    <div class="pfStat"><strong>${info.out_of_scope_edges}</strong><span>范围外连接</span></div>
  `;
  const diff = pf.diff || {};
  $('preflightDiff').textContent = diff.has_baseline
    ? `${diff.label}（新增 ${diff.added_edges.length} 条，减少 ${diff.removed_edges.length} 条）`
    : '基线对比：暂无基线（首次正式应用后将建立基线）';

  const body = $('preflightBody');
  body.replaceChildren();

  const renderSection = (list, cls, icon) => {
    for (const item of list) {
      const details = document.createElement('details');
      details.className = `pfGroup ${cls}`;
      details.open = cls === 'blocker';
      const summary = document.createElement('summary');
      summary.textContent = `${icon} ${item.title}`;
      details.append(summary);
      const p = document.createElement('p');
      p.className = 'mutedSmall';
      p.textContent = item.detail;
      details.append(p);
      for (const obj of item.items || []) {
        const row = document.createElement('div');
        row.className = 'pfItemRow';
        const span = document.createElement('span');
        span.textContent = `${obj.label}${obj.detail ? ' — ' + obj.detail : ''}`;
        const locateBtn = button('定位', () => {
          $('preflightDialog').close();
          returnToPreflightAfterLocate = true;
          if (obj.type === 'node') {
            if (data.base_map && !node(obj.id)?.map_anchor) step = 'map';
            chooseNode(obj.id, false, true);
            locateSelection();
          } else if (obj.type === 'edge') {
            step = 'review';
            chooseEdge(obj.id, true);
            locateSelection();
          }
          renderButtons();
        });
        row.append(span, locateBtn);
        details.append(row);
      }
      body.append(details);
    }
  };

  renderSection(pf.blockers || [], 'blocker', '⛔');
  renderSection(pf.warnings || [], 'warning', '⚠');
  if (!pf.blockers.length && !pf.warnings.length) {
    const okBox = document.createElement('div');
    okBox.className = 'pfGroup info';
    okBox.textContent = '✅ 所有检查项均已通过，可直接应用到分析。';
    body.append(okBox);
  }

  $('confirmApplyBtn').disabled = !pf.can_apply;
  $('preflightBackupBtn').hidden = true;
  $('preflightApplyHint').textContent = pf.can_apply
    ? '正式应用将先保存当前草稿，再更新分析端使用的正式拓扑快照。'
    : `存在 ${pf.blockers.length} 项阻塞问题，解决后才能正式应用；您仍可先保存草稿。`;
}

async function save(apply = false) {
  if (busy || !await commitNode() || busy) return;
  busy = true;
  saveActivity = apply ? '正在应用到分析…' : '正在保存草稿…';
  renderSaveState();
  renderButtons();
  notice(saveActivity);
  try {
    const result = await api(apply ? 'apply' : 'save', {data});
    data = result.data;
    dirty = false;
    autoSaveFailed = false;
    latestRecovery = null;
    clearTimeout(autoSaveTimer);
    saveActivity = '';
    savedState = apply ? '已应用到分析' : '草稿已保存';
    if (result.preflight) latestPreflight = result.preflight;
    if (apply && $('preflightDialog').open) $('preflightDialog').close();
    returnToPreflightAfterLocate = false;
    renderRecoveryBanner();
    render();
    notice(
      apply
        ? `已应用到分析：${result.nodes} 个 500kV 节点、${result.edges} 条拓扑线路（可计算 ${result.calculable_edges} 条，缺价跳过 ${result.skipped_edges} 条）。`
        : '草稿已保存，恢复副本已清理。',
      'success'
    );
  } catch (err) {
    saveActivity = apply ? '应用失败' : '保存失败';
    if (err.conflict) {
      $('preflightBackupBtn').hidden = false;
      notice(`${saveActivity}：${err.message}（可点击“导出备份”另存当前编辑，不会覆盖其他窗口数据）`, 'error');
    } else {
      notice(`${saveActivity}：${err.message}`, 'error');
    }
  } finally {
    busy = false;
    renderSaveState();
    renderButtons();
  }
}

/* ---------- Async Prelabel & Batch Confirm ---------- */
async function startPrelabel() {
  if (busy || activePrelabelTask || !await commitNode()) return;
  const scopeVal = $('prelabelScope').value;
  const limit = scopeVal === 'all' ? null : Number(scopeVal);
  busy = true;
  renderButtons();
  try {
    const res = await api('auto-label/start', {
      data,
      limit,
      engine: $('ocrEngine').value,
      provider: $('visionProvider').value,
    });
    activePrelabelTask = res.task_id;
    $('prelabelProgress').hidden = false;
    $('prelabelStatusText').textContent = `已启动自动初标（目标 ${res.total} 组）…`;
    $('prelabelBar').removeAttribute('value');
    $('prelabelGradeCounts').textContent = '';
    pollPrelabelStatus();
  } catch (err) {
    notice('启动自动初标失败：' + err.message, 'error');
  } finally {
    busy = false;
    renderButtons();
  }
}

async function pollPrelabelStatus() {
  if (!activePrelabelTask) return;
  try {
    const st = await api(`auto-label/status?task_id=${encodeURIComponent(activePrelabelTask)}`);
    $('prelabelStatusText').textContent = st.message || '正在处理…';
    if (st.phase === 'matching' && st.total > 0) {
      $('prelabelBar').max = st.total;
      $('prelabelBar').value = st.processed;
    } else {
      $('prelabelBar').removeAttribute('value');
    }
    const c = st.counts || {};
    $('prelabelGradeCounts').textContent = `高可信 ${c.high_confidence || 0} · 需复核 ${c.review_required || 0} · 冲突 ${c.conflict || 0} · 未识别 ${c.unmatched || 0}`;

    if (st.status === 'running') {
      prelabelPollTimer = setTimeout(pollPrelabelStatus, 600);
      return;
    }
    const finishedId = activePrelabelTask;
    activePrelabelTask = null;
    $('prelabelProgress').hidden = true;
    renderButtons();

    if (st.status === 'failed') {
      notice(`自动初标失败（阶段：${st.failed_phase || '未知'}）：${st.error}`, 'error');
      return;
    }
    if (st.status === 'cancelled') {
      if (st.result_ready && st.report?.candidates > 0) {
        const mergeOk = await confirmEditorAction(`任务已取消，已完成 ${st.processed} 组并生成 ${st.report.candidates} 个候选。是否合并已完成候选？`, '合并已完成候选');
        if (!mergeOk) {
          notice('已取消自动初标，未合并部分候选。');
          return;
        }
      } else {
        notice('自动初标任务已取消。');
        return;
      }
    }
    if (st.result_ready) {
      const beforeSnap = captureSnapshot();
      const merged = await api('auto-label/merge', {task_id: finishedId, data});
      pushUndo(beforeSnap);
      data = merged.data;
      step = 'map';
      $('filter').value = 'candidate';
      selected = null;
      edge = null;
      markDirty();
      render();
      const r = merged.report || {};
      const cnt = r.counts || {};
      notice(`自动初标完成：处理 ${r.processed ?? r.sampled} 组，合并 ${merged.merged} 个候选${merged.skipped_modified ? `（跳过已人工修改 ${merged.skipped_modified} 个）` : ''}；高可信 ${cnt.high_confidence || 0} · 需复核 ${cnt.review_required || 0} · 冲突 ${cnt.conflict || 0} · 未识别 ${cnt.unmatched || 0}。`, 'success');
    }
  } catch (err) {
    activePrelabelTask = null;
    $('prelabelProgress').hidden = true;
    renderButtons();
    notice('查询初标进度失败：' + err.message, 'error');
  }
}

/* ---------- Canvas Pointer & Gesture Events ---------- */
svg.addEventListener('wheel', event => {
  event.preventDefault();
  if (!data || gesture) return;
  const p = point(event);
  const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? svg.clientHeight : 1;
  if (event.shiftKey || (!event.deltaY && event.deltaX)) {
    view.x -= (event.deltaX || event.deltaY) * unit;
    autoFit = false;
    scheduleTransform(true);
  } else {
    zoom(Math.exp(Math.max(-1, Math.min(1, -event.deltaY * unit * .003))), p.x, p.y);
  }
}, {passive: false});

svg.addEventListener('keydown', event => {
  if (!data || event.target !== svg) return;
  const offsets = {ArrowLeft: [32, 0], ArrowRight: [-32, 0], ArrowUp: [0, 32], ArrowDown: [0, -32]};
  const offset = offsets[event.key];
  if (offset) { view.x += offset[0]; view.y += offset[1]; autoFit = false; scheduleTransform(true); }
  else if (event.key === '+' || event.key === '=') zoom(1.3);
  else if (event.key === '-') zoom(1 / 1.3);
  else if (event.key === 'Home') fit();
  else return;
  event.preventDefault();
});

svg.addEventListener('gesturestart', event => { event.preventDefault(); gesture = {scale: event.scale || 1}; }, {passive: false});
svg.addEventListener('gesturechange', event => {
  event.preventDefault();
  if (!gesture || !data) return;
  const p = gesturePoint(event);
  zoom(event.scale / gesture.scale, p.x, p.y);
  gesture.scale = event.scale;
}, {passive: false});
svg.addEventListener('gestureend', event => { event.preventDefault(); gesture = null; }, {passive: false});

svg.addEventListener('pointerdown', event => {
  if (!data || busy) return;
  hideHoverCard();
  drag = {type: 'pan', start: point(event), offset: {x: view.x, y: view.y}, moved: false};
  svg.setPointerCapture(event.pointerId);
});

svg.addEventListener('pointermove', event => {
  lastPoint = point(event);
  pointerScreen = lastPoint;
  if (data) pointerWorld = world(lastPoint);

  if (drag) {
    const p = lastPoint;
    if (Math.hypot(p.x - drag.start.x, p.y - drag.start.y) > 3) drag.moved = true;
    if (!drag.moved) return;
    autoFit = false;
    if (drag.type === 'pan') {
      view.x = drag.offset.x + p.x - drag.start.x;
      view.y = drag.offset.y + p.y - drag.start.y;
      scheduleTransform(false);
    } else if (step === 'map' && !node(drag.id).map_anchor && node(drag.id).map_candidate) {
      node(drag.id).map_candidate.point = world(p);
      scheduleNodeDragUpdate(drag.id);
    } else {
      node(drag.id)[step === 'diagram' ? 'anchor' : 'map_anchor'] = world(p);
      scheduleNodeDragUpdate(drag.id);
    }
    return;
  }

  // Lightweight preview-only update (never rebuilds nodes/edges/list!)
  if (data && !spacePanPrevMode && (mode === 'mark' || mode === 'connect')) {
    if (mode === 'connect' && source) {
      let bestId = null, bestDist = 26;
      for (const n of data.nodes) {
        if (n.id === source || !visible(n)) continue;
        const an = anchor(n);
        const sx = an.x * view.k + view.x, sy = an.y * view.k + view.y;
        const d = Math.hypot(sx - lastPoint.x, sy - lastPoint.y);
        if (d < bestDist) { bestDist = d; bestId = n.id; }
      }
      snappedTargetId = bestId;
    } else {
      snappedTargetId = null;
    }
    drawPreview();
  }
});

svg.addEventListener('pointerleave', () => {
  pointerWorld = null;
  snappedTargetId = null;
  drawPreview();
  hideHoverCard();
});

svg.addEventListener('pointerup', async event => {
  if (!drag) return;
  const finished = drag;
  drag = null;
  if (svg.hasPointerCapture(event.pointerId)) svg.releasePointerCapture(event.pointerId);

  if (finished.type === 'pan' && finished.moved) {
    scheduleDraw();
    return;
  }

  if (finished.type === 'node' && finished.moved) {
    if (step === 'map' && !node(finished.id).map_anchor && node(finished.id).map_candidate) {
      const after = clone(node(finished.id).map_candidate.point);
      node(finished.id).map_candidate.point = finished.before;
      await transaction(d => {
        for (const n of d.nodes.filter(n => groupKey(n) === groupKey(node(finished.id)))) {
          if (n.map_candidate) n.map_candidate.point = clone(after);
        }
      });
      return;
    }
    const field = step === 'diagram' ? 'anchor' : 'map_anchor';
    const after = clone(node(finished.id)[field]);
    node(finished.id)[field] = finished.before;
    await transaction(d => {
      if (field === 'map_anchor') markStation(d, finished.id, after);
      else {
        const n = d.nodes.find(o => o.id === finished.id);
        n.anchor = after;
        n.diagram_manual = true;
      }
    });
  } else if (finished.type === 'pan' && !finished.moved && !spacePanPrevMode && step === 'map' && mode === 'mark' && selected) {
    const p = point(event);
    const x = (p.x - view.x) / view.k, y = (p.y - view.y) / view.k;
    if (!data.base_map) { notice('请先导入底图。', 'warning'); return; }
    if (x < 0 || y < 0 || x > data.base_map.width || y > data.base_map.height) {
      notice('请在底图范围内落点标注。', 'warning');
      return;
    }
    const id = selected;
    if (await transaction(d => markStation(d, id, {x, y}))) {
      notice(`${label(node(id))} 已标注；已加入自动备份。`, 'success');
      if ($('continuous').checked) nextStation(id);
      else { mode = 'select'; renderButtons(); drawPreview(); }
    }
  }
});

svg.addEventListener('pointercancel', () => {
  if (drag?.type === 'node') {
    const n = node(drag.id);
    if (step === 'map' && !n.map_anchor && n.map_candidate) n.map_candidate.point = drag.before;
    else n[step === 'diagram' ? 'anchor' : 'map_anchor'] = drag.before;
  }
  drag = null;
  draw();
});

let previousSize = null;
new ResizeObserver(() => {
  const size = {w: svg.clientWidth, h: svg.clientHeight};
  if (!size.w || !size.h) return;
  if (previousSize) {
    view.x += (size.w - previousSize.w) / 2;
    view.y += (size.h - previousSize.h) / 2;
    scheduleTransform(true);
  } else {
    fit();
  }
  previousSize = size;
}).observe(svg);

/* ---------- Helpers for Map Step ---------- */
function markStation(d, id, pt) {
  const current = d.nodes.find(n => n.id === id);
  for (const n of d.nodes.filter(n => groupKey(n) === groupKey(current))) {
    n.map_anchor = pt ? clone(pt) : null;
    delete n.map_candidate;
  }
  d.schematic_generated = false;
}

function nextStation(previous, skip = false) {
  if (skip && node(previous)) skippedNodes.add(groupKey(node(previous)));
  const candidates = data.nodes.filter(n => n.present && unmarked(n) && !skippedNodes.has(groupKey(n)));
  const next = candidates.find(n => n.voltage === node(previous)?.voltage) || candidates[0];
  $('search').value = '';
  selected = null;
  edge = null;
  if (next) {
    $('filter').value = 'unmarked';
    chooseNode(next.id, false, true);
    render(true);
  } else {
    mode = 'select';
    render();
    notice('当前待标注站点已处理完毕；可切换“全部节点”查看或进入“② 核对连接”。', 'success');
  }
}

function nextCandidateStation() {
  const values = data.nodes.filter(n => n.present && n.map_candidate && !n.map_anchor && !rejectedCandidates.has(groupKey(n)));
  if (!values.length) {
    notice('当前没有剩余待复核的初标候选。', 'success');
    return;
  }
  const idx = values.findIndex(n => n.id === selected);
  const next = values[(idx + 1) % values.length];
  step = 'map';
  $('filter').value = 'candidate';
  $('search').value = '';
  chooseNode(next.id, true, true);
  locateSelection();
  render(true);
}

async function updateBasemap() {
  const id = data.base_map?.id;
  if (id === mapIdentity) return;
  mapIdentity = id;
  if (mapURL) { URL.revokeObjectURL(mapURL); mapURL = null; }
  $('baseImage').removeAttribute('href');
  if (!id) return;
  try {
    const response = await fetch('/api/base-map/' + id, {headers: {'X-Editor-Token': token}});
    if (!response.ok) throw new Error('底图文件不在本机，请重新导入同一底图或带底图的备份。');
    const blob = await response.blob();
    if (mapIdentity !== id) return;
    mapURL = URL.createObjectURL(blob);
    $('baseImage').setAttribute('href', mapURL);
  } catch (err) {
    notice(err.message, 'error');
  }
}

async function setStep(value) {
  if (busy || !await commitNode()) return;
  cancelConnect(true);
  step = value;
  if (value === 'map') {
    $('search').value = '';
    $('filter').value = 'unmarked';
  } else if (value === 'review') {
    if (!edge) {
      const first = nextPendingEdgeKey(null);
      if (first) { edge = first; selected = null; }
    }
  } else if (value === 'diagram') {
    try { latestPreflight = await api('preflight', {data}); } catch {}
  }
  render(true);
  if (value === 'review' && edge) {
    const e = data.edges.find(item => key(item) === edge);
    if (e) ensureVisible([anchor(node(e.a)), anchor(node(e.b))].filter(Boolean));
  } else {
    fit();
  }
  notice(
    value === 'map'
      ? '① 标注站点：选站名后点底图落点；拖动空白平移，拖动圆点微调。'
      : value === 'review'
        ? '② 核对连接：按 Enter 或点击“确认并下一条”快速核对正常连接，按 C 连线。'
        : '③ 生成简图：查看预检结果并生成或微调简图布局。'
  );
}

async function generate(reset = false) {
  if (busy || !await commitNode()) return;
  if (!data.base_map) {
    step = 'diagram';
    render();
    fit();
    notice('当前为已有简图；导入底图后可开始标注。');
    return;
  }
  if (reset && !await confirmEditorAction('按底图重新排版会替换简图中的手动位置，保留底图标注。可以撤销。', '重新排版')) return;
  busy = true;
  renderButtons();
  try {
    const beforeSnap = captureSnapshot();
    const result = await api('generate', {data, reset_layout: reset});
    pushUndo(beforeSnap);
    data = result.data;
    step = 'diagram';
    selected = null;
    edge = null;
    mode = 'select';
    markDirty();
    latestPreflight = await api('preflight', {data}).catch(() => null);
    render();
    fit();
    notice('简图已生成，仅显示已标注站点及确认连接；可拖动微调位置，底图标注不变。', 'success');
  } catch (err) {
    notice(err.message, 'error');
  } finally {
    busy = false;
    renderButtons();
  }
}

/* ---------- Event Bindings ---------- */
$('fit').onclick = fit;
$('zoomIn').onclick = () => zoom(1.3);
$('zoomOut').onclick = () => zoom(1 / 1.3);
$('locate').onclick = locateSelection;
for (const id of ['v500', 'v220', 'vNone']) $(id).onchange = () => { autoFit ? fit() : draw(); };

$('search').oninput = () => renderList();
$('filter').onchange = () => { renderList(); renderButtons(); };
$('voltageFilter').onchange = () => { renderList(); renderButtons(); };
$('reviewSearch').oninput = () => renderReviewList();
$('edgeScope').onchange = () => draw();
$('prelabelScope').onchange = () => renderButtons();
$('visionProvider').onchange = () => renderButtons();

for (const btn of document.querySelectorAll('.tabBtn')) {
  btn.onclick = () => {
    reviewTab = btn.dataset.reviewTab;
    renderReviewList();
  };
}
$('showRemainingReview').onclick = () => {
  const b = getReviewBuckets();
  reviewTab = b.skipped.length ? 'skipped' : (b.abnormal.length ? 'abnormal' : 'reviewed');
  renderReviewList();
};

$('selectMode').onclick = () => cancelConnect();
$('cancelMode').onclick = () => cancelConnect();
$('exitModeBanner').onclick = () => {
  if (mode === 'connect') cancelConnect();
  else { mode = 'select'; renderButtons(); drawPreview(); }
};
$('connectMode').onclick = async () => {
  if (busy || !await commitNode()) return;
  mode = 'connect';
  source = anchor(node(selected)) ? selected : null;
  renderButtons();
  drawPreview();
  notice(source ? `起点：${label(node(source))}；请点击终点节点。` : '请在画布或列表中选择起点节点。');
};
$('startConnection').onclick = () => $('connectMode').click();

$('confirmSameStationCheck').onchange = () => {
  $('confirmConnection').disabled = !$('confirmSameStationCheck').checked;
};
$('connectionDialog').addEventListener('cancel', event => { event.preventDefault(); pendingConnect = null; $('connectionDialog').close(); });
$('confirmConnection').onclick = async () => {
  if (!pendingConnect || !$('confirmSameStationCheck').checked) return;
  const {a, b, existingEdge} = pendingConnect;
  pendingConnect = null;
  $('connectionDialog').close();
  if (existingEdge) {
    const nextKey = nextPendingEdgeKey(existingEdge);
    await transaction(d => {
      const target = d.edges.find(e => key(e) === existingEdge);
      if (target) { target.kind = 'transformer'; target.station_verified = true; target.reviewed = true; }
      if (d.base_map) d.schematic_generated = false;
    }, () => {
      edge = nextKey && nextKey !== existingEdge ? nextKey : existingEdge;
      selected = null;
    });
    notice('已核实同一物理站并确认站内变压器。', 'success');
  } else {
    await createConnectionBetween(a, b, true);
  }
};

$('confirmNextEdge').onclick = confirmCurrentEdgeAndNext;
$('skipEdge').onclick = skipCurrentEdge;
$('reviewEdge').onclick = confirmCurrentEdgeAndNext;
$('verifyTransformerBtn').onclick = () => {
  const e = data.edges.find(item => key(item) === edge);
  if (!e) return;
  pendingConnect = {a: e.a, b: e.b, existingEdge: edge};
  $('connectionTitle').textContent = '核实跨电压连接';
  $('connectionFrom').textContent = '起点：' + label(node(e.a));
  $('connectionTo').textContent = '终点：' + label(node(e.b));
  $('connectionHint').textContent = '确认两端属于同一物理变电站后，将以“站内变压器”确认此连接。';
  $('confirmSameStationCheck').checked = false;
  $('confirmConnection').disabled = true;
  $('connectionDialog').showModal();
};
$('unreviewEdge').onclick = () => transaction(d => {
  const target = d.edges.find(e => key(e) === edge);
  if (target) target.reviewed = false;
  if (d.base_map) d.schematic_generated = false;
});
$('updateEdge').onclick = () => transaction(d => {
  const target = d.edges.find(e => key(e) === edge);
  if (target) {
    target.kind = $('edgeKind').value;
    if (d.base_map) { target.reviewed = false; d.schematic_generated = false; }
  }
});
$('updateNode').onclick = () => commitNode();

$('save').onclick = () => save(false);
$('apply').onclick = () => openPreflight();
$('openPreflightFromDiagram').onclick = () => openPreflight();
$('refreshPreflight').onclick = () => openPreflight();
$('confirmApplyBtn').onclick = () => save(true);
$('preflightBackupBtn').onclick = () => $('export').click();
$('returnPreflight').onclick = () => { returnToPreflightAfterLocate = false; openPreflight(); };
$('retryAutoSave').onclick = () => runAutoSave();

$('undo').onclick = () => {
  if (!undoStack.length || busy) return;
  redoStack.push(captureSnapshot());
  restoreSnapshot(undoStack.pop());
  markDirty();
  render(true);
  notice('已撤销，并还原原对象与视野。');
};
$('redo').onclick = () => {
  if (!redoStack.length || busy) return;
  undoStack.push(captureSnapshot());
  restoreSnapshot(redoStack.pop());
  markDirty();
  render(true);
  notice('已重做。');
};

$('delete').onclick = async () => {
  const id = selected, value = edge;
  if (!id && !value) return;
  let msg = '';
  if (id) {
    const deg = data.edges.filter(e => e.a === id || e.b === id).length;
    msg = `删除站点「${node(id)?.name}」及其关联的 ${deg} 条线路？可以撤销。`;
  } else {
    const e = data.edges.find(item => key(item) === value);
    msg = `删除连接「${node(e?.a)?.name} — ${node(e?.b)?.name}」？可以撤销。`;
  }
  if (!await confirmEditorAction(msg, '确认删除')) return;
  if (id !== selected || value !== edge) return;
  if (await transaction(draft => {
    if (id) {
      draft.nodes = draft.nodes.filter(n => n.id !== id);
      draft.edges = draft.edges.filter(e => e.a !== id && e.b !== id);
    } else {
      draft.edges = draft.edges.filter(e => key(e) !== value);
    }
    if (draft.base_map) draft.schematic_generated = false;
  }, () => { selected = null; edge = null; })) {
    notice('已删除，可按 Ctrl+Z 撤销。');
  }
};

$('cleanMissing').onclick = async () => {
  const ids = new Set(data.nodes.filter(n => !n.present).map(n => n.id));
  const edgeCount = data.edges.filter(e => ids.has(e.a) || ids.has(e.b)).length;
  if (!ids.size || !await confirmEditorAction(`清理 ${ids.size} 个缺失节点及其 ${edgeCount} 条关联线路？可以撤销。`, '确认清理')) return;
  if (await transaction(d => {
    d.nodes = d.nodes.filter(n => !ids.has(n.id));
    d.edges = d.edges.filter(e => !ids.has(e.a) && !ids.has(e.b));
  })) {
    for (const id of ids) checked.delete(id);
    notice('缺失节点及关联线路已清理，可撤销。');
  }
};

/* ---------- Manual Transit Station Dialog ---------- */
$('addManualStation').onclick = () => {
  $('manualName').value = '';
  $('manualVoltage').value = '500';
  $('manualCity').value = '';
  $('manualError').hidden = true;
  $('manualStationDialog').showModal();
  $('manualName').focus();
};
$('cancelManualStation').onclick = () => $('manualStationDialog').close();
$('manualStationForm').onsubmit = async event => {
  event.preventDefault();
  if (busy) return;
  const name = $('manualName').value.trim();
  const voltage = $('manualVoltage').value ? Number($('manualVoltage').value) : null;
  const city = $('manualCity').value.trim();
  $('manualError').hidden = true;
  busy = true;
  renderButtons();
  try {
    const beforeSnap = captureSnapshot();
    const res = await api('add-manual-station', {data, name, voltage, city});
    $('manualStationDialog').close();
    if (res.duplicate) {
      step = data.base_map ? 'map' : 'diagram';
      $('filter').value = 'all';
      chooseNode(res.node_id, false, true);
      if (anchor(node(res.node_id))) locateSelection();
      notice(res.message, 'warning');
    } else {
      pushUndo(beforeSnap);
      data = res.data;
      step = data.base_map ? 'map' : 'diagram';
      $('filter').value = data.base_map ? 'unmarked' : 'all';
      selected = res.node_id;
      edge = null;
      mode = data.base_map ? 'mark' : 'select';
      markDirty();
      render(true);
      notice(`${res.message}；${data.base_map ? '请在底图上点选其真实位置。' : '可点击“将所选节点放入图中”放置位置。'}`, 'success');
    }
  } catch (err) {
    $('manualError').textContent = err.message;
    $('manualError').hidden = false;
  } finally {
    busy = false;
    renderButtons();
  }
};

/* ---------- Recovery Actions ---------- */
$('openRecovery').onclick = () => { $('fileMenu').open = false; $('recoveryBanner').hidden = false; };
$('recoverDraft').onclick = async () => {
  if (!latestRecovery || busy) return;
  busy = true;
  renderButtons();
  try {
    const res = await api('recovery/load', {session_id: latestRecovery.session_id});
    pushUndo(captureSnapshot());
    data = res.data;
    const ctx = res.context || {};
    step = ctx.step || (data.base_map ? 'map' : 'diagram');
    selected = ctx.selected && node(ctx.selected) ? ctx.selected : null;
    edge = ctx.edge && data.edges.some(e => key(e) === ctx.edge) ? ctx.edge : null;
    if (ctx.view) { view = ctx.view; autoFit = false; }
    latestRecovery = null;
    dirty = true;
    renderRecoveryBanner();
    render(true);
    notice(
      res.revision_conflict
        ? '已恢复草稿副本（注意：磁盘已有更新版本，保存前建议先导出备份）。'
        : '已恢复未保存的草稿副本，请确认后保存草稿。',
      res.revision_conflict ? 'warning' : 'success'
    );
  } catch (err) {
    notice('恢复副本失败：' + err.message, 'error');
  } finally {
    busy = false;
    renderButtons();
  }
};
$('keepSaved').onclick = () => { $('recoveryBanner').hidden = true; notice('已保留当前已保存版本，您随时可从“文件与备份”中恢复副本。'); };
$('discardRecovery').onclick = async () => {
  if (!latestRecovery) return;
  await api('recovery/discard', {session_id: latestRecovery.session_id}).catch(() => {});
  latestRecovery = null;
  renderRecoveryBanner();
  notice('已放弃并清理恢复副本。');
};

/* ---------- Prelabel & Batch Confirm Buttons ---------- */
$('autoLabel').onclick = startPrelabel;
$('cancelPrelabel').onclick = async () => {
  if (!activePrelabelTask) return;
  await api('auto-label/cancel', {task_id: activePrelabelTask}).catch(() => {});
  $('prelabelStatusText').textContent = '正在停止派发新分组，等待当前步骤结束…';
};
$('nextCandidate').onclick = nextCandidateStation;
$('acceptCandidate').onclick = async () => {
  const n = node(selected);
  if (!n?.map_candidate) return;
  const id = n.id;
  if (await transaction(d => markStation(d, id, n.map_candidate.point))) {
    notice('初标已接受，已定位下一待复核候选。', 'success');
    nextCandidateStation();
  }
};
$('rejectCandidate').onclick = async () => {
  const n = node(selected);
  if (!n?.map_candidate) return;
  rejectedCandidates.add(groupKey(n));
  if (await transaction(d => {
    for (const o of d.nodes.filter(o => groupKey(o) === groupKey(n))) delete o.map_candidate;
  })) {
    notice('初标已拒绝，可撤销；已定位下一待复核候选。');
    nextCandidateStation();
  }
};
$('batchConfirm').onclick = () => {
  const groups = eligibleHighConfidenceGroupsInFilter();
  if (!groups.length) return;
  const allCands = filteredNodes().filter(n => n.present && !n.map_anchor && n.map_candidate);
  const excludedCount = new Set(allCands.filter(n => n.map_candidate.grade !== 'high_confidence').map(groupKey)).size;
  $('batchConfirmSummary').textContent = `当前筛选范围内将批量确认 ${groups.length} 组高可信站点（排除 ${excludedCount} 组需复核/冲突候选），一次提交、一次可撤销。`;
  const box = $('batchConfirmDetails');
  box.replaceChildren();
  for (const [st, v] of groups) {
    const row = document.createElement('div');
    row.className = 'pfItemRow';
    row.textContent = `${st} · ${v}kV`;
    box.append(row);
  }
  $('batchConfirmDialog').showModal();
};
$('confirmBatchBtn').onclick = async () => {
  const groups = eligibleHighConfidenceGroupsInFilter();
  $('batchConfirmDialog').close();
  if (!groups.length || busy) return;
  busy = true;
  renderButtons();
  try {
    const beforeSnap = captureSnapshot();
    const res = await api('batch-confirm-candidates', {data, groups});
    pushUndo(beforeSnap);
    data = res.data;
    markDirty();
    render();
    notice(`已批量确认 ${res.confirmed_groups} 组（${res.confirmed_nodes} 个节点），可按 Ctrl+Z 一次性撤销。`, 'success');
  } catch (err) {
    notice('批量确认失败（未部分写入）：' + err.message, 'error');
  } finally {
    busy = false;
    renderButtons();
  }
};

/* ---------- File Import / Export / Misc ---------- */
$('comparePrices').onclick = () => {
  const current = node(selected);
  if (!current) return;
  const nodes = data.nodes.filter(n => n.station === current.station && n.voltage === current.voltage);
  const headers = [...new Set(nodes.flatMap(n => n.curve_headers || data.headers))];
  const table = $('pricesTable');
  table.replaceChildren();
  const add = (parent, tag, text) => { const c = document.createElement(tag); c.textContent = text; parent.append(c); return c; };
  const head = document.createElement('tr');
  add(head, 'th', '时点');
  for (const n of nodes) add(head, 'th', label(n) + (n.present ? '' : ' [缺失]') + (n.pending ? ' [待对应]' : ''));
  table.append(head);
  for (const header of headers) {
    const values = nodes.map(n => { const i = (n.curve_headers || data.headers).indexOf(header); return i < 0 ? null : n.curve[i] ?? null; });
    const row = document.createElement('tr');
    if (new Set(values).size > 1) row.className = 'priceDifference';
    add(row, 'th', header);
    for (const value of values) add(row, 'td', value === null ? '—' : String(value));
    table.append(row);
  }
  $('pricesDialog').showModal();
};

$('place').onclick = () => {
  const ids = data.nodes.filter(n => !n.anchor && (checked.has(n.id) || n.id === selected)).map(n => n.id);
  const cols = Math.ceil(Math.sqrt(ids.length * data.image.width / data.image.height));
  const rows = Math.ceil(ids.length / cols);
  transaction(d => {
    ids.forEach((id, i) => {
      d.nodes.find(n => n.id === id).anchor = {
        x: (i % cols + 1) * d.image.width / (cols + 1),
        y: (Math.floor(i / cols) + 1) * d.image.height / (rows + 1),
      };
    });
  });
};

async function resolve(old) {
  if (!selected || busy) return;
  busy = true;
  renderButtons();
  try {
    const beforeSnap = captureSnapshot();
    const result = await api('resolve', {data, candidate: selected, old});
    pushUndo(beforeSnap);
    data = result.data;
    selected = result.selected;
    markDirty();
    render();
    notice('价格节点已确认。', 'success');
  } catch (err) {
    notice(err.message, 'error');
  } finally {
    busy = false;
    renderButtons();
  }
}
$('resolveOld').onclick = () => resolve($('oldNode').value);
$('resolveNew').onclick = () => resolve(null);

$('export').onclick = async () => {
  $('fileMenu').open = false;
  if (!data || busy) return;
  const committed = await commitNode();
  busy = true;
  renderButtons();
  notice('正在准备拓扑备份…');
  try {
    let backup = data, missingBasemap = false;
    try { backup = (await api('backup', {data})).data; }
    catch { missingBasemap = Boolean(data.base_map); }
    const blob = new Blob([JSON.stringify(backup, null, 2)], {type: 'application/json'});
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = '500和220kV拓扑.json';
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    const notes = [];
    if (missingBasemap) notes.push('恢复时需重新导入同一底图。');
    if (!committed) notes.push('备份使用图中数据，请另行保留未应用的属性输入。');
    notice(['已开始下载拓扑备份。', ...notes].join(' '), notes.length ? 'warning' : 'success');
  } catch (err) {
    notice('导出备份失败：' + err.message, 'error');
  } finally {
    busy = false;
    renderButtons();
  }
};

$('importMap').onclick = () => { $('fileMenu').open = false; $('mapFile').click(); };
$('emptyImportMap').onclick = () => $('mapFile').click();
$('importPrices').onclick = () => { $('fileMenu').open = false; $('pricesFile').click(); };
$('emptyImportPrices').onclick = () => $('pricesFile').click();
$('importJson').onclick = () => { $('fileMenu').open = false; $('jsonFile').click(); };

$('pricesFile').onchange = async () => {
  const file = $('pricesFile').files[0];
  if (!file || busy) return;
  busy = true;
  renderButtons();
  notice('正在读取电价表并同步节点…');
  try {
    const imported = await api('read-prices', file, true, file.name);
    const beforeSnap = captureSnapshot();
    const result = await api('sync', {data, imported});
    pushUndo(beforeSnap);
    data = result.data;
    if (data.base_map) data.schematic_generated = false;
    selected = null;
    edge = null;
    markDirty();
    render();
    const s = data.summary;
    notice(`同步完成：新增 ${s.added}，更新 ${s.updated}，缺失 ${s.missing}，待对应 ${s.pending}；手工中转站与已有连接已按规则保留或转正。`, 'success');
  } catch (err) {
    notice(err.message, 'error');
  } finally {
    busy = false;
    $('pricesFile').value = '';
    renderButtons();
  }
};

$('jsonFile').onchange = async () => {
  const file = $('jsonFile').files[0];
  if (!file) return;
  try {
    let candidate = JSON.parse(await file.text());
    candidate.revision = data.revision;
    candidate = (await api('import-backup', {data: candidate})).data;
    if (dirty && !await confirmEditorAction('当前有未保存修改。用备份替换后可以撤销。', '用备份替换')) return;
    pushUndo(captureSnapshot());
    data = candidate;
    mapIdentity = null;
    selected = null;
    edge = null;
    step = data.base_map ? 'map' : 'diagram';
    $('filter').value = data.base_map ? 'unmarked' : 'all';
    markDirty();
    render();
    fit();
    notice('备份已导入，检查后保存草稿。', 'success');
  } catch (err) {
    notice(err.message, 'error');
  } finally {
    $('jsonFile').value = '';
  }
};

$('mapFile').onchange = async () => {
  const file = $('mapFile').files[0];
  if (!file || busy) return;
  busy = true;
  renderButtons();
  notice('正在读取底图，保留原始清晰度…');
  try {
    const metadata = await api('read-map', file, true, file.name);
    if (data.base_map && data.base_map.id !== metadata.id && !await confirmEditorAction('更换底图会清除原底图标注，保留节点、连接和简图布局。可以撤销。', '更换底图')) {
      notice('已取消更换底图，原标注保留。');
      return;
    }
    const beforeSnap = captureSnapshot();
    const proposed = clone(data);
    if (proposed.base_map?.id !== metadata.id) {
      for (const n of proposed.nodes) { delete n.map_anchor; delete n.map_candidate; }
      for (const e of proposed.edges) e.reviewed = false;
      proposed.schematic_generated = false;
    }
    proposed.base_map = metadata;
    await api('validate', {data: proposed});
    pushUndo(beforeSnap);
    data = proposed;
    selected = null;
    edge = null;
    step = 'map';
    mode = 'select';
    skippedNodes.clear();
    skippedEdges.clear();
    $('filter').value = 'unmarked';
    mapIdentity = null;
    markDirty();
    render();
    fit();
    notice('底图已载入；请选择左侧站名，再在图中落点标注。', 'success');
  } catch (err) {
    notice(err.message, 'error');
  } finally {
    busy = false;
    $('mapFile').value = '';
    renderButtons();
  }
};

$('stepMap').onclick = () => setStep('map');
$('stepReview').onclick = () => setStep('review');
$('stepDiagram').onclick = () => setStep('diagram');
$('generateDiagramBtn').onclick = () => generate(false);
$('resetLayout').onclick = () => generate(true);
$('skip').onclick = () => nextStation(selected, true);
$('clearMark').onclick = () => transaction(d => markStation(d, selected, null));
$('closeInspector').onclick = () => { selected = null; edge = null; cancelConnect(true); render(); };
$('openShortcuts').onclick = () => $('shortcutsDialog').showModal();

async function load() {
  const result = await api('state');
  data = result.data;
  latestRecovery = result.recovery || null;
  mapIdentity = null;
  dirty = result.dirty;
  saveActivity = '';
  savedState = '已加载保存的拓扑';
  undoStack = [];
  redoStack = [];
  selected = null;
  edge = null;
  source = null;
  pendingConnect = null;
  mode = 'select';
  step = data.base_map ? 'map' : 'diagram';
  $('filter').value = data.base_map ? 'unmarked' : 'all';
  renderRecoveryBanner();
  render();
  fit();
  notice(data.base_map
    ? '先选左侧站名，再点底图落点；完成标点后进入“② 核对连接”和“③ 生成简图”。'
    : '已有简图可直接微调；导入底图后可开始底图标注与核对。');
}

$('reload').onclick = async () => {
  $('fileMenu').open = false;
  if (!dirty || await confirmEditorAction('重新加载会放弃未保存的修改。', '放弃并重新加载')) {
    load().catch(err => notice(err.message, 'error'));
  }
};

window.addEventListener('beforeunload', event => {
  if (dirty) { event.preventDefault(); event.returnValue = ''; }
});

/* ---------- Global Keyboard Shortcuts (Section 3.3) ---------- */
function isEditableTarget(target) {
  if (!target) return false;
  if (target.isContentEditable) return true;
  return /INPUT|SELECT|TEXTAREA/.test(target.tagName);
}

window.addEventListener('keydown', event => {
  if (event.isComposing) return;
  const openDialog = document.querySelector('dialog[open]');
  if (event.key === 'Escape') {
    if (openDialog) return; // let native dialog cancel handle topmost dialog
    const menu = document.querySelector('details[open].more, details[open].legendMenu');
    if (menu) {
      menu.open = false;
      menu.querySelector('summary')?.focus();
      event.preventDefault();
      return;
    }
    if (mode === 'connect') { cancelConnect(); event.preventDefault(); return; }
    if (mode === 'mark') { mode = 'select'; renderButtons(); drawPreview(); event.preventDefault(); return; }
    return;
  }
  if (openDialog) return;

  // Space hold -> temporary pan mode
  if (event.code === 'Space' && !isEditableTarget(event.target) && event.target.tagName !== 'BUTTON') {
    if (!spacePanPrevMode) {
      spacePanPrevMode = mode;
      renderModeBanner();
      drawPreview();
    }
    event.preventDefault();
    return;
  }

  if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 's') {
    event.preventDefault();
    save(false);
    return;
  }
  if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'z' && !isEditableTarget(event.target)) {
    event.preventDefault();
    $(event.shiftKey ? 'redo' : 'undo').click();
    return;
  }

  if (isEditableTarget(event.target)) return;

  const lower = event.key.toLowerCase();
  if (lower === 'c' && !event.ctrlKey && !event.metaKey && !event.altKey && step !== 'map') {
    event.preventDefault();
    $('connectMode').click();
  } else if (lower === 'n' && !event.ctrlKey && !event.metaKey && !event.altKey) {
    event.preventDefault();
    if (step === 'map') {
      if (data?.nodes.some(n => n.present && n.map_candidate && !n.map_anchor)) nextCandidateStation();
      else nextStation(selected, false);
    } else if (step === 'review') {
      const next = nextPendingEdgeKey(edge);
      if (next) chooseEdge(next, true);
      else notice('没有下一条可核对连接。');
    }
  } else if (lower === 'f' && !event.ctrlKey && !event.metaKey && !event.altKey) {
    event.preventDefault();
    fit();
  } else if (lower === 'l' && !event.ctrlKey && !event.metaKey && !event.altKey) {
    event.preventDefault();
    locateSelection();
  } else if (event.key === 'Enter' && !event.repeat && event.target.tagName !== 'BUTTON' && event.target.tagName !== 'SUMMARY') {
    if (step === 'map' && selected && node(selected)?.map_candidate && !node(selected)?.map_anchor) {
      event.preventDefault();
      $('acceptCandidate').click();
    } else if (step === 'review' && edge) {
      event.preventDefault();
      confirmCurrentEdgeAndNext();
    }
  } else if ((event.key === 'Delete' || event.key === 'Backspace') && event.target.tagName !== 'BUTTON') {
    if (step === 'map' && selected && node(selected)?.map_candidate && !node(selected)?.map_anchor) {
      event.preventDefault();
      $('rejectCandidate').click();
    } else if (selected || edge) {
      event.preventDefault();
      $('delete').click();
    }
  }
});

window.addEventListener('keyup', event => {
  if (event.code === 'Space' && spacePanPrevMode) {
    mode = spacePanPrevMode;
    spacePanPrevMode = null;
    renderModeBanner();
    drawPreview();
  }
});

load().catch(err => notice(err.message, 'error'));
