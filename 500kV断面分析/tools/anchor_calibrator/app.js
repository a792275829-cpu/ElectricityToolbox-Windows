const state={candidates:[],positions:new Map(),selected:null,filter:"all",scale:1,x:0,y:0,drag:null,draft:null};
const $=s=>document.querySelector(s);const viewer=$("#viewer"),stage=$("#stage"),overlay=$("#overlay");
const mapWidth = 7111, mapHeight = 5025;
const preview = $("#pointPreview"), pointStatus = $("#pointStatus");
const directions = {ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1]};
let dirty = false;
let saving = false;
let keyboardPoint = null;
let viewerWidth = viewer.clientWidth, viewerHeight = viewer.clientHeight;
new ResizeObserver(() => {
  const width = viewer.clientWidth, height = viewer.clientHeight;
  if (!width || !height) return;
  if (viewerWidth && viewerHeight) {
    const dx = (width - viewerWidth) / 2, dy = (height - viewerHeight) / 2;
    state.x += dx;
    state.y += dy;
    if (state.drag) { state.drag.startX += dx; state.drag.startY += dy; }
    apply();
  }
  viewerWidth = width;
  viewerHeight = height;
}).observe(viewer);
function anchorNotice(text, kind = 'info') {
  const status = $("#saveState");
  status.dataset.kind = kind;
  status.textContent = text;
}
function setDraft(point) {
  cancelPointPreview();
  state.draft = point;
  dirty = true;
  anchorNotice("锚点未保存");
  drawOverlay();
}
const statusText={verified:"已确认",candidate:"候选",unresolved:"待处理"};
async function api(path, options) {
  const response = await fetch(path, options);
  const result = await response.json().catch(() => null);
  if (!response.ok || result === null) {
    throw new Error(result?.error || "本地校准服务暂不可用，请重试。");
  }
  return result;
}
async function init(){const data=await api("/api/data");state.candidates=data.candidates.nodes;state.positions=new Map(data.positions.nodes.map(n=>[n.name,n]));renderList();fit();selectNode(state.candidates.find(n=>state.positions.get(n.name)?.status!=="verified")||state.candidates[0]);}
function renderList() {
  const query = $("#search").value.trim();
  const nodes = state.candidates.filter(node => node.name.includes(query) &&
    (state.filter === "all" || state.positions.get(node.name)?.status === state.filter));
  const list = $("#nodeList");
  const focusedName = document.activeElement?.dataset.nodeName;
  const fragment = document.createDocumentFragment();
  let nextFocus;
  for (const node of nodes) {
    const position = state.positions.get(node.name);
    const selected = state.selected?.name === node.name;
    const button = document.createElement("button");
    button.dataset.nodeName = node.name;
    button.className = `node ${position?.status || "unresolved"}${selected ? " active" : ""}`;
    button.setAttribute("aria-pressed", String(selected));
    button.textContent = node.name;
    const status = document.createElement("span");
    status.className = "status";
    status.textContent = statusText[position?.status] || "待处理";
    button.append(status);
    button.onclick = () => selectNode(node);
    if (node.name === focusedName) nextFocus = button;
    fragment.append(button);
  }
  list.replaceChildren(fragment);
  nextFocus?.focus({preventScroll: true});
  const counts = {verified: 0, candidate: 0, unresolved: 0};
  state.positions.forEach(position => counts[position.status]++);
  $("#summary").textContent = `${state.candidates.length}个节点 · ${counts.verified}已确认 · ${counts.candidate}候选 · ${counts.unresolved}待处理`;
}
async function selectNode(node) {
  if (!node || saving) return;
  if (dirty && !await confirmEditorAction("当前锚点尚未保存。切换节点会放弃本次修改。", "放弃并切换")) return;
  cancelPointPreview();
  dirty = false;
  state.selected = node;
  const position = state.positions.get(node.name);
  state.draft = position?.anchor ? {...position.anchor} : null;
  anchorNotice(state.draft ? "已读取保存的锚点" : "尚未保存锚点");
  $("#nodeTitle").textContent = node.name;
  const first = node.text_candidates[0];
  $("#nodeMeta").textContent = first ? `OCR：${first.record_text} · ${first.match_source} ${first.match_score}` : "没有可靠OCR匹配";
  renderList();
  drawOverlay();
  focusSelection();
}
function svg(tag,attrs){const el=document.createElementNS("http://www.w3.org/2000/svg",tag);for(const [k,v] of Object.entries(attrs))el.setAttribute(k,v);return el}
function drawOverlay(){overlay.innerHTML="";if(!state.selected)return;const first=state.selected.text_candidates[0];if(first?.box){const b=first.box;overlay.appendChild(svg("rect",{x:b.x,y:b.y,width:b.width,height:b.height,fill:"rgba(255,77,109,.12)",stroke:"#ff4d6d","stroke-width":8}))}const circles=first?.circle_candidates||[];circles.forEach((c,i)=>{overlay.appendChild(svg("circle",{cx:c.x,cy:c.y,r:Math.max(c.radius,24),fill:"none",stroke:"white","stroke-width":14}));overlay.appendChild(svg("circle",{cx:c.x,cy:c.y,r:Math.max(c.radius,24),fill:"rgba(255,227,48,.09)",stroke:"#784600","stroke-width":7,"data-index":i}));const text=svg("text",{x:c.x+35,y:c.y-30,fill:"#111","font-size":44,"font-weight":900,stroke:"white","stroke-width":8,"paint-order":"stroke"});text.textContent=String(i+1);overlay.appendChild(text)});if(state.draft){overlay.appendChild(svg("circle",{cx:state.draft.x,cy:state.draft.y,r:34,fill:"none",stroke:"white","stroke-width":18}));overlay.appendChild(svg("circle",{cx:state.draft.x,cy:state.draft.y,r:34,fill:"rgba(53,212,255,.15)",stroke:"#164775","stroke-width":10}));overlay.appendChild(svg("line",{x1:state.draft.x-50,y1:state.draft.y,x2:state.draft.x+50,y2:state.draft.y,stroke:"#164775","stroke-width":6}));overlay.appendChild(svg("line",{x1:state.draft.x,y1:state.draft.y-50,x2:state.draft.x,y2:state.draft.y+50,stroke:"#164775","stroke-width":6}))}}
function focusSelection() {
  const box = state.selected?.text_candidates[0]?.box;
  const point = state.draft || (box && {x: box.x + box.width / 2, y: box.y + box.height / 2});
  if (point) focusPoint(point, 1);
}
function focusPoint(point, scale) {
  state.scale = scale;
  state.x = viewer.clientWidth / 2 - point.x * scale;
  state.y = viewer.clientHeight / 2 - point.y * scale;
  apply();
}
function fit() {
  viewerWidth = viewer.clientWidth;
  viewerHeight = viewer.clientHeight;
  if (!viewerWidth || !viewerHeight) return;
  const scale = Math.min(viewerWidth / mapWidth, viewerHeight / mapHeight) * .96;
  focusPoint({x: mapWidth / 2, y: mapHeight / 2}, scale);
}
function apply() {
  stage.style.transform = `translate(${state.x}px,${state.y}px) scale(${state.scale})`;
  const baseline = Math.min(viewer.clientWidth / mapWidth, viewer.clientHeight / mapHeight) * .96;
  if (baseline) $('#zoomReset').textContent = Math.round(state.scale / baseline * 100) + '%';
  showPointPreview();
}
function cancelPointPreview() {
  keyboardPoint = null;
  preview.hidden = true;
  pointStatus.textContent = "";
}
function showPointPreview() {
  if (!keyboardPoint) return;
  preview.style.left = `${state.x + keyboardPoint.x * state.scale}px`;
  preview.style.top = `${state.y + keyboardPoint.y * state.scale}px`;
  preview.hidden = false;
}
viewer.addEventListener("blur", cancelPointPreview);
viewer.addEventListener("keydown", event => {
  if (!state.selected || saving || event.altKey || event.ctrlKey || event.metaKey) return;
  if (event.key === "Escape" && keyboardPoint) {
    event.preventDefault();
    cancelPointPreview();
    return;
  }
  const direction = directions[event.key];
  if (!direction && event.key !== "Enter") return;
  event.preventDefault();
  const center = {x: (viewer.clientWidth / 2 - state.x) / state.scale,
                  y: (viewer.clientHeight / 2 - state.y) / state.scale};
  const point = keyboardPoint || state.draft || center;
  const step = event.shiftKey ? 10 : 1;
  const clamp = (value, limit) => Math.max(0, Math.min(limit, value));
  const next = {x: clamp(point.x + (direction?.[0] || 0) * step, mapWidth),
                y: clamp(point.y + (direction?.[1] || 0) * step, mapHeight)};
  const coordinates = `${next.x.toFixed(2)}, ${next.y.toFixed(2)}`;
  if (event.key === "Enter") {
    if (event.repeat) return;
    setDraft({x: Number(next.x.toFixed(2)), y: Number(next.y.toFixed(2))});
    anchorNotice(`已取点：${coordinates}。请选择「保存锚点」。`);
    return;
  }
  keyboardPoint = next;
  const x = state.x + next.x * state.scale, y = state.y + next.y * state.scale;
  if (x < 12 || x > viewer.clientWidth - 12 || y < 12 || y > viewer.clientHeight - 12) {
    focusPoint(next, state.scale);
  } else {
    showPointPreview();
  }
  pointStatus.textContent = `准星坐标：${coordinates}`;
});
function zoomBy(factor, x = viewer.clientWidth / 2, y = viewer.clientHeight / 2) {
  const next = Math.max(.08, Math.min(4, state.scale * factor));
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
viewer.addEventListener("pointerdown",e=>{if(e.button!==0)return;viewer.setPointerCapture(e.pointerId);state.drag={id:e.pointerId,x:e.clientX,y:e.clientY,startX:state.x,startY:state.y,moved:false}});viewer.addEventListener("pointermove",e=>{if(!state.drag||state.drag.id!==e.pointerId)return;const dx=e.clientX-state.drag.x,dy=e.clientY-state.drag.y;if(Math.abs(dx)+Math.abs(dy)>5)state.drag.moved=true;state.x=state.drag.startX+dx;state.y=state.drag.startY+dy;apply()});viewer.addEventListener("pointerup",e=>{if(!state.drag||state.drag.id!==e.pointerId)return;if(!state.drag.moved){const rect=viewer.getBoundingClientRect();if(!saving&&state.selected)setDraft({x:Math.round((e.clientX-rect.left-state.x)/state.scale*100)/100,y:Math.round((e.clientY-rect.top-state.y)/state.scale*100)/100})}state.drag=null});
async function save(status="verified") {
  if (!state.selected || !state.draft || saving) return;
  saving = true;
  $("#accept").disabled = true;
  anchorNotice("正在保存锚点…");
  const name = state.selected.name;
  let saved = false;
  try {
    const result = await api(`/api/nodes/${encodeURIComponent(name)}`, {
      method: "PATCH", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({anchor: state.draft, status, source: "manual-calibration"})
    });
    state.positions.set(name, result);
    dirty = false;
    saved = true;
    renderList();
  } catch (error) {
    anchorNotice(`保存失败：${error.message}`, 'error');
  } finally {
    saving = false;
    $("#accept").disabled = false;
  }
  if (saved) {
    if (status === "verified") move(1);
    anchorNotice(`${name}锚点已保存`, 'success');
  }
}
function move(delta){const visible=state.candidates.filter(n=>state.filter==="all"||state.positions.get(n.name)?.status===state.filter);const index=Math.max(0,visible.findIndex(n=>n.name===state.selected?.name));selectNode(visible[(index+delta+visible.length)%visible.length])}
$("#fit").onclick=fit;$("#previous").onclick=()=>move(-1);$("#next").onclick=()=>move(1);$("#accept").onclick=()=>save();$("#search").oninput=renderList;
const filterButtons = document.querySelectorAll(".filters button");
for (const button of filterButtons) {
  button.onclick = () => {
    state.filter = button.dataset.filter;
    for (const filter of filterButtons) {
      const selected = filter === button;
      filter.classList.toggle("active", selected);
      filter.setAttribute("aria-pressed", String(selected));
    }
    renderList();
  };
}
document.addEventListener("keydown", event => {
  if (event.defaultPrevented || event.isComposing || document.querySelector("dialog[open]")) return;
  if (event.ctrlKey && event.key.toLowerCase() === "s") {
    event.preventDefault();
    if (dirty) void save();
    return;
  }
  if (event.target.matches("input,button,select,textarea") || saving) return;
  if (event.key === "Enter") save();
  if (event.key.toLowerCase() === "n") move(1);
  const number = Number(event.key);
  if (number >= 1 && number <= 8) {
    const circle = state.selected?.text_candidates[0]?.circle_candidates[number - 1];
    if (circle) setDraft({x: circle.x, y: circle.y});
  }
});
window.addEventListener("beforeunload", event => {
  if (!dirty) return;
  event.preventDefault();
  event.returnValue = "";
});
init().catch(error => anchorNotice('加载失败：' + error.message, 'error'));
