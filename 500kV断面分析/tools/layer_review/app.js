const $=s=>document.querySelector(s), viewer=$('#viewer'),stage=$('#stage'),overlay=$('#overlay');
const state={nodes:[],selected:null,draft:null,scale:1,x:0,y:0,drag:null,dirty:false,positionCandidate:null};
let draftRevision = 0;
let viewerWidth = viewer.clientWidth, viewerHeight = viewer.clientHeight;
new ResizeObserver(() => {
  const width = viewer.clientWidth, height = viewer.clientHeight;
  if (!width || !height) return;
  if (viewerWidth && viewerHeight) {
    const dx = (width - viewerWidth) / 2, dy = (height - viewerHeight) / 2;
    state.x += dx;
    state.y += dy;
    if (state.drag) { state.drag.ox += dx; state.drag.oy += dy; }
    apply();
  }
  viewerWidth = width;
  viewerHeight = height;
}).observe(viewer);
function reviewNotice(text, kind = 'info') {
  const message = kind === 'error' ? $('#reviewError') : $('#message');
  const other = kind === 'error' ? $('#message') : $('#reviewError');
  other.textContent = '';
  other.removeAttribute('data-kind');
  message.dataset.kind = kind;
  message.textContent = text;
}
function markDirty() {
  draftRevision += 1;
  state.dirty = true;
  reviewNotice('校对记录有未保存修改');
}
const fields=['name','voltage','mapping','mapping_status','position_status','note'];
const nodeSearchText = new Map();
let searchTimer;
function indexNode(node) {
  nodeSearchText.set(node.id, [node.name, node.base, node.tiles, node.strong, node.weak]
    .map(value => typeof value === 'string' ? value : JSON.stringify(value))
    .join(' ').toLowerCase());
}
function setReviewNodes(nodes) {
  state.nodes = nodes;
  nodeSearchText.clear();
  nodes.forEach(indexNode);
  renderList();
}
function renderList() {
  clearTimeout(searchTimer);
  if (!nodeSearchText.size && !state.nodes.length) return;
  const query = $('#search').value.trim().toLowerCase(), filter = $('#filter').value;
  const list = $('#list'), focusedId = document.activeElement?.dataset.nodeId;
  const fragment = document.createDocumentFragment();
  let nextFocus;
  for (const node of state.nodes) {
    if (query && !nodeSearchText.get(node.id).includes(query)) continue;
    if ((filter === 'mapping' && node.mapping_status !== '待核验') ||
        (filter === 'position' && node.position_status !== '待定位') ||
        (filter === 'confirmed' && node.mapping_status !== '已确认') ||
        (filter === 'hasCandidate' && !node.position_candidates?.length) ||
        (filter === 'noCandidate' && node.position_candidates?.length)) continue;
    const button = document.createElement('button');
    button.type = 'button';
    button.dataset.nodeId = node.id;
    button.className = 'node' + (state.selected === node ? ' active' : '');
    button.setAttribute('aria-pressed', String(state.selected === node));
    const title = document.createElement('span'), sub = document.createElement('small');
    title.textContent = node.name;
    sub.textContent = `${node.voltage} · 映射${node.mapping_status} · 坐标${node.position_status}`;
    button.append(title, sub);
    button.onclick = () => select(node);
    if (node.id === focusedId) nextFocus = button;
    fragment.append(button);
  }
  list.replaceChildren(fragment);
  nextFocus?.focus({preventScroll: true});
  if (!list.children.length) list.textContent = '没有符合条件的节点。';
  const total = state.nodes.length;
  const withCandidates = state.nodes.filter(n => n.position_candidates?.length).length;
  const mapped = state.nodes.filter(n => n.mapping_status === '已确认').length;
  const positioned = state.nodes.filter(n => n.position_status === '已确认').length;
  const summary = `${total} 条名称 · 有位置线索 ${withCandidates} · 映射已确认 ${mapped} · 坐标已确认 ${positioned}`;
  if ($('#summary').textContent !== summary) $('#summary').textContent = summary;
}
async function select(node) {
  if (!node || state.selected === node || $('#save').disabled) return;
  if (state.dirty && !await confirmEditorAction('当前修改尚未保存。切换节点会放弃这些修改。', '放弃并切换')) return;
  state.selected = node;
  state.draft = node.anchor ? {...node.anchor} : null;
  state.dirty = false;
  cancelPointPreview();
  for (const field of fields) $('#' + field).value = node[field];
  $('#title').textContent = node.name;
  $('#candidates').textContent = JSON.stringify({来源名称:node.base,分片线索:node.tiles,强匹配:node.strong,弱匹配:node.weak},null,2);
  reviewNotice('已载入校对记录');
  setupLocations(node);
  draw();
  renderList();
  if (node.anchor) focusPoint(node.anchor, .75);
  else if (node.position_candidates?.length) focusCandidate();
  else focusTile();
}
function draw(){overlay.replaceChildren();$('#coordinates').textContent=state.draft?`坐标：${state.draft.x}, ${state.draft.y}`:'尚未选择坐标';if(state.positionCandidate){const p=state.positionCandidate;const marker=document.createElementNS('http://www.w3.org/2000/svg','circle');for(const [k,v] of Object.entries({cx:p.point.x,cy:p.point.y,r:38,fill:'none',stroke:'#ff9900','stroke-width':10}))marker.setAttribute(k,v);overlay.append(marker);if(p.box){const rect=document.createElementNS('http://www.w3.org/2000/svg','rect');for(const [k,v] of Object.entries({x:p.box.x,y:p.box.y,width:p.box.width,height:p.box.height,fill:'none',stroke:'#ff9900','stroke-width':6}))rect.setAttribute(k,v);overlay.append(rect)}}if(!state.draft)return;const c=document.createElementNS('http://www.w3.org/2000/svg','circle');for(const [k,v] of Object.entries({cx:state.draft.x,cy:state.draft.y,r:35,fill:'none',stroke:'#e52236','stroke-width':12}))c.setAttribute(k,v);overlay.append(c)}
function apply() {
  stage.style.transform = `translate(${state.x}px,${state.y}px) scale(${state.scale})`;
  const baseline = Math.min(viewer.clientWidth / mapWidth, viewer.clientHeight / mapHeight) * .97;
  if (baseline) $('#zoomReset').textContent = Math.round(state.scale / baseline * 100) + '%';
  showPointPreview();
}
const mapWidth = 7111, mapHeight = 5025;
const preview = $('#pointPreview'), pointStatus = $('#pointStatus');
let keyboardPoint = null;
function cancelPointPreview() {
  keyboardPoint = null;
  preview.hidden = true;
  pointStatus.textContent = '';
}
function showPointPreview() {
  if (!keyboardPoint) return;
  preview.hidden = false;
  preview.style.left = `${state.x + keyboardPoint.x * state.scale}px`;
  preview.style.top = `${state.y + keyboardPoint.y * state.scale}px`;
}
function setPoint(point) {
  state.draft = {x: Math.round(point.x * 100) / 100, y: Math.round(point.y * 100) / 100};
  $('#position_status').value = '候选';
  markDirty();
  draw();
}
const directions = {ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1]};
viewer.addEventListener('blur', cancelPointPreview);
viewer.addEventListener('keydown', event => {
  if (!state.selected || event.altKey || event.ctrlKey || event.metaKey) return;
  const direction = directions[event.key];
  if (event.key === 'Escape' && keyboardPoint) {
    event.preventDefault();
    cancelPointPreview();
    return;
  }
  if (!direction && event.key !== 'Enter') return;
  event.preventDefault();
  const clamp = (value, limit) => Math.max(0, Math.min(limit, value));
  const center = {x: (viewer.clientWidth / 2 - state.x) / state.scale,
                  y: (viewer.clientHeight / 2 - state.y) / state.scale};
  const point = keyboardPoint || state.draft || state.positionCandidate?.point || center;
  const step = event.shiftKey ? 10 : 1;
  keyboardPoint = {
    x: clamp(point.x + (direction?.[0] || 0) * step, mapWidth),
    y: clamp(point.y + (direction?.[1] || 0) * step, mapHeight)
  };
  if (direction) {
    const x = state.x + keyboardPoint.x * state.scale, y = state.y + keyboardPoint.y * state.scale;
    if (x < 12 || x > viewer.clientWidth - 12 || y < 12 || y > viewer.clientHeight - 12) {
      focusPoint(keyboardPoint, state.scale);
    } else showPointPreview();
    pointStatus.textContent = `准星坐标：${keyboardPoint.x.toFixed(2)}, ${keyboardPoint.y.toFixed(2)}`;
  } else {
    setPoint(keyboardPoint);
    cancelPointPreview();
    pointStatus.textContent = `已取点。${$('#coordinates').textContent}，请保存校对记录。`;
  }
});
function setupLocations(n){const sel=$('#positionCandidate');sel.replaceChildren();for(const [i,c] of (n.position_candidates||[]).entries()){const opt=document.createElement('option');opt.value=String(i);opt.textContent=`${i+1}. ${c.kind}${c.warning?' · 待核验':''}`;sel.append(opt)}if(!sel.options.length){const opt=document.createElement('option');opt.textContent='无坐标候选';opt.value='';sel.append(opt)}const ts=$('#tile');ts.replaceChildren();for(const t of n.tiles||[]){const opt=document.createElement('option');opt.value=t;opt.textContent=t;ts.append(opt)}state.positionCandidate=n.position_candidates?.[0]||null;showCandidateInfo()}
function showCandidateInfo(){const c=state.positionCandidate;$('#candidateInfo').textContent=c?`${c.source}${c.warning?'；'+c.warning:''}`:'无可用坐标候选，请查看图块';$('#useCandidate').disabled=!c||c.kind==='OCR文字框';$('#focusCandidate').disabled=!c}
function focusPoint(p,scale){const r=viewer.getBoundingClientRect();state.scale=scale;state.x=r.width/2-p.x*scale;state.y=r.height/2-p.y*scale;apply()}
function focusCandidate(){const c=state.positionCandidate;if(c)focusPoint(c.point,0.75)}
function focusTile(){const m=/^r(\d\d)c(\d\d)$/.exec($('#tile').value);if(!m)return;const y=(Number(m[1])-1)*943.75,x=(Number(m[2])-1)*1122.2,r=viewer.getBoundingClientRect();const scale=Math.min(r.width/1500,r.height/1250)*0.95;focusPoint({x:x+750,y:y+625},scale)}
$('#positionCandidate').onchange=()=>{state.positionCandidate=state.selected?.position_candidates?.[Number($('#positionCandidate').value)]||null;showCandidateInfo();draw();focusCandidate()};$('#focusCandidate').onclick=focusCandidate;$('#focusTile').onclick=focusTile;$('#tile').onchange=focusTile;$('#useCandidate').onclick=()=>{if(!state.positionCandidate||state.positionCandidate.kind==='OCR文字框')return;state.draft={...state.positionCandidate.point};$('#position_status').value='候选';markDirty();draw()};

function fit(){const r=viewer.getBoundingClientRect();if(!r.width||!r.height)return;viewerWidth=viewer.clientWidth;viewerHeight=viewer.clientHeight;state.scale=Math.min(r.width/7111,r.height/5025)*.97;state.x=(r.width-7111*state.scale)/2;state.y=(r.height-5025*state.scale)/2;apply()}
function zoomBy(factor, x = viewer.clientWidth / 2, y = viewer.clientHeight / 2) {
  const next = Math.max(.04, Math.min(4, state.scale * factor));
  state.x = x - (x - state.x) * next / state.scale;
  state.y = y - (y - state.y) * next / state.scale;
  state.scale = next;
  apply();
}
viewer.addEventListener('wheel', event => {
  event.preventDefault();
  const rect = viewer.getBoundingClientRect();
  const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? rect.height : 1;
  if (event.shiftKey || (!event.deltaY && event.deltaX)) {
    state.x -= (event.deltaX || event.deltaY) * unit;
    apply();
    return;
  }
  const factor = Math.exp(Math.max(-1, Math.min(1, -event.deltaY * unit * .003)));
  zoomBy(factor, event.clientX - rect.left, event.clientY - rect.top);
}, {passive: false});
$('#zoomOut').onclick = () => zoomBy(1 / 1.3);
$('#zoomIn').onclick = () => zoomBy(1.3);
$('#zoomReset').onclick = fit;
viewer.addEventListener('pointerdown',e=>{if(e.button!==0)return;viewer.setPointerCapture(e.pointerId);state.drag={id:e.pointerId,x:e.clientX,y:e.clientY,ox:state.x,oy:state.y,moved:false}});viewer.addEventListener('pointermove',e=>{const d=state.drag;if(!d||d.id!==e.pointerId)return;let dx=e.clientX-d.x,dy=e.clientY-d.y;if(Math.abs(dx)+Math.abs(dy)>5)d.moved=true;state.x=d.ox+dx;state.y=d.oy+dy;apply()});viewer.addEventListener('pointerup',e=>{const d=state.drag;if(!d||d.id!==e.pointerId)return;if(!d.moved&&state.selected){const r=viewer.getBoundingClientRect(),x=(e.clientX-r.left-state.x)/state.scale,y=(e.clientY-r.top-state.y)/state.scale;if(x>=0&&x<=7111&&y>=0&&y<=5025){cancelPointPreview();setPoint({x,y})}}state.drag=null});
for(const f of fields)$('#'+f).addEventListener('input',markDirty);$('#clear').onclick=()=>{state.draft=null;$('#position_status').value='待定位';markDirty();draw()};$('#fit').onclick=fit;$('#search').oninput = event => {
  if (event.isComposing) return;
  clearTimeout(searchTimer);
  searchTimer = setTimeout(renderList, 120);
};
$('#search').addEventListener('compositionend', () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(renderList, 120);
});$('#filter').onchange=renderList;
$('#save').onclick = async () => {
  if (!state.selected || $('#save').disabled) return;
  const revision = draftRevision;
  const patch = Object.fromEntries(fields.map(field => [field, $('#' + field).value]));
  patch.anchor = state.draft;
  $('#save').disabled = true;
  reviewNotice('正在保存校对记录…');
  try {
    const result = await reviewStore.save(state.selected.id, patch);
    Object.assign(state.selected, result);
    indexNode(state.selected);
    state.dirty = draftRevision !== revision;
    if (state.dirty) reviewNotice('校对记录仍有未保存修改');
    else reviewNotice('校对记录已保存', 'success');
    $('#title').textContent = result.name;
    renderList();
  } catch (error) {
    reviewNotice('保存失败：' + error.message, 'error');
  } finally {
    $('#save').disabled = false;
  }
};
document.addEventListener('keydown', event => {
  if (!event.ctrlKey || event.key.toLowerCase() !== 's' || event.isComposing ||
      event.defaultPrevented || document.querySelector('dialog[open]')) return;
  event.preventDefault();
  if (state.dirty) $('#save').click();
});
window.addEventListener('beforeunload', event => {
  if (!state.dirty) return;
  event.preventDefault();
  event.returnValue = '';
});
reviewStore.load().then(data => {
  fit();
  setReviewNodes(data.nodes);
  if (data.nodes.length) void select(data.nodes[0]);
  else $('#summary').textContent = '没有可校对的节点。';
}).catch(error => {
  console.error(error);
  $('#summary').textContent = '校对记录未能加载。';
  reviewNotice('加载失败，请重新打开校对平台。离线版可从 JSON 备份恢复。', 'error');
});
