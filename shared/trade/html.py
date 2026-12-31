"""Shared HTML presentation for the two trade report builders."""

from html import escape

from shared.common.ui_palette import (
    ACCENT, BACKGROUND, BORDER, ERROR, MUTED, SELECTED, SIDEBAR, SUCCESS, SURFACE, TEXT,
)


_REPORT_CSS = f"""
:root {{
  --paper:{BACKGROUND}; --sheet:{SURFACE}; --ink:{TEXT}; --muted:{MUTED};
  --line:{BORDER}; --accent:{ACCENT}; --tint:{SELECTED}; --stripe:{SIDEBAR};
  --positive:{SUCCESS}; --negative:{ERROR}; --print-paper:white;
}}
""" + """
* { box-sizing:border-box; }
body {
  margin:0; background:var(--paper); color:var(--ink);
  font:1rem/1.6 "Segoe UI","Microsoft YaHei UI","Microsoft YaHei",sans-serif;
  display:grid; grid-template-columns:12rem minmax(0,1fr); align-items:start;
}
.sidebar {
  position:sticky; top:0; max-height:100vh; max-height:100dvh; overflow:auto;
  padding:1.75rem 1rem; border-inline-end:1px solid var(--line); align-self:start;
}
.sidebar ul { list-style:none; margin:0; padding:0; display:grid; gap:.2rem; }
.sidebar a {
  display:block; padding:.5rem .65rem; border-radius:.25rem;
  color:var(--ink); text-decoration:none; font-weight:600;
}
.sidebar a:hover { background:var(--tint); color:var(--accent); text-decoration:underline; }
.sidebar { scroll-target-group:auto; }
.sidebar a:is(:target-current, .target-current) {
  background:var(--tint); color:var(--accent);
  text-decoration:underline; text-underline-offset:.2em;
}
.skip-link {
  position:fixed; inset:.6rem auto auto .6rem; z-index:3;
  padding:.45rem .7rem; background:var(--sheet); color:var(--ink);
}
.skip-link:not(:focus) { transform:translateY(calc(-100% - 1rem)); }
:focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
.wrap { width:100%; min-width:0; max-width:100rem; padding:clamp(.85rem, 3vw, 2.5rem); }
.report-header {
  padding:clamp(1rem, 3vw, 2rem); border-radius:.45rem .45rem 0 0;
  border-block-end:4px solid var(--accent); background:var(--tint); color:var(--ink);
}
h1 { margin:0; font-size:clamp(1.45rem, 1.15rem + 1.3vw, 2.3rem); line-height:1.25; }
.meta {
  display:flex; align-items:baseline; gap:.35rem .9rem; flex-wrap:wrap;
  margin-top:.65rem; font-variant-numeric:tabular-nums;
}
.pill { color:var(--accent); font-weight:600; }
h2 {
  margin:2rem 0 .65rem; padding-block-end:.35rem; border-block-end:2px solid var(--line);
  font-size:1.35rem; scroll-margin-top:1rem;
}
h2:target { border-color:var(--accent); color:var(--accent); }
h3 { margin:0 0 .55rem; font-size:1.08rem; }
h4 { margin:0 0 .5rem; font-size:1rem; }
.card {
  margin:.75rem 0; padding:clamp(.75rem, 2vw, 1.25rem);
  background:var(--sheet); border:1px solid var(--line); border-radius:.3rem;
}
.kpis {
  display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:1px;
  margin:.75rem 0; border:1px solid var(--line); background:var(--line);
}
.kpi { min-width:0; padding:.75rem; background:var(--sheet); }
.kpi span { display:block; color:var(--muted); font-size:.85rem; }
.kpi b {
  display:block; color:var(--accent); font-size:clamp(1rem, .9rem + .65vw, 1.5rem);
  font-variant-numeric:tabular-nums; overflow-wrap:anywhere;
}
.table-scroll {
  max-inline-size:100%; overflow:auto; border:1px solid var(--line);
  border-radius:.2rem; margin:.55rem 0;
}
.table-scroll:has(.detail-table) { max-block-size:min(34rem, 70vh); max-block-size:min(34rem, 70dvh); }
table { inline-size:100%; border-spacing:0; font-size:.85rem; font-variant-numeric:tabular-nums; }
th,td {
  padding:.42rem .65rem; border-block-end:1px solid var(--line);
  text-align:right; white-space:nowrap; vertical-align:top;
}
th { background:var(--tint); }
thead { position:sticky; inset-block-start:0; z-index:1; }
td:first-child,th:first-child { text-align:left; }
tbody tr:nth-child(even) { background:var(--stripe); }
tbody tr:last-child > * { border-block-end:0; }
.detail-table th:first-child {
  position:sticky; inset-inline-start:0; background:var(--sheet);
  border-inline-end:1px solid var(--line);
}
.detail-table thead th:first-child { background:var(--tint); z-index:2; }
.table-scroll:focus-visible { outline-offset:3px; }
.detail-table tbody tr:nth-child(even) th:first-child { background:var(--stripe); }
.ok { color:var(--positive); font-weight:700; }
.bad { color:var(--negative); font-weight:700; }
.visually-hidden {
  position:absolute; inline-size:1px; block-size:1px; padding:0; margin:-1px;
  overflow:hidden; clip-path:inset(50%); white-space:nowrap;
}
.note,.muted,.method { color:var(--muted); font-size:.9rem; }
.method { margin:.75rem 0; max-inline-size:74ch; }
.report-actions { margin-block-start: .8rem; }
.report-actions button {
  font: inherit; color: var(--ink); background: var(--sheet); border: 1px solid var(--accent);
  border-radius: 6px; padding: .3rem .75rem; cursor: pointer;
}
.back-to-top { display: inline-block; margin-block-start: .85rem; color: var(--accent); }
td.table-empty { color: var(--muted); text-align: center; }
.method p { margin:.45rem 0 0; }
.split + .split { margin-top:1.3rem; padding-top:.85rem; border-block-start:1px solid var(--line); }
.toc a { margin-inline-end:.65rem; color:var(--accent); }
@media (max-width:56rem) {
  body { display:block; }
  .sidebar { position:static; padding:.65rem .85rem; border-inline-end:0; border-block-end:1px solid var(--line); }
  .sidebar ul { display:flex; flex-wrap:wrap; }
  .kpis { grid-template-columns:repeat(2,minmax(0,1fr)); }
}
@page { size: A4 landscape; margin: 12mm; }
@media print {
  body { display:block; background:var(--print-paper); }
  .sidebar,.skip-link,.report-actions,.back-to-top { display:none; }
  .wrap { max-width:none; padding:0; }
  .report-header { background:var(--print-paper); color:var(--ink); padding:0 0 .6rem; }
  .pill { color:var(--ink); }
  .table-scroll,.table-scroll:has(.detail-table) { overflow:visible; max-block-size:none; }
  thead,.detail-table th:first-child { position:static; }
  table { table-layout:auto; }
  h1,h2,h3,h4,caption { break-after:avoid; }
  th,td { padding:.25rem .3rem; white-space:normal; overflow-wrap:anywhere; }
  .detail-table { font-size:8.5pt; }
  .detail-table th:first-child { min-inline-size:0; }
  thead { display:table-header-group; }
  tr { break-inside:avoid; }
}
@media (forced-colors: active) {
  :root { --paper:Canvas; --sheet:Canvas; --ink:CanvasText; --muted:CanvasText;
          --line:CanvasText; --accent:LinkText; --tint:Canvas; --stripe:Canvas;
          --positive:CanvasText; --negative:CanvasText; --print-paper:Canvas; }
  .sidebar a[aria-current], :focus-visible { outline-color:Highlight; }
  .sidebar a[aria-current] { outline:1px solid Highlight; }
  .report-header { border-block-end-color:CanvasText; }
}
"""

_REPORT_NAV_JS = """
const entries = Array.from(document.querySelectorAll('.sidebar a'), link => ({
  link, heading: document.getElementById(decodeURIComponent(link.hash.slice(1))),
})).filter(({heading}) => heading);

function setCurrent(link) {
  for (const entry of entries) {
    if (entry.link === link) entry.link.setAttribute('aria-current', 'location');
    else entry.link.removeAttribute('aria-current');
  }
}

function trackReadingPosition(syncCurrent, onResize = syncCurrent) {
  let timer;
  const schedule = () => {
    clearTimeout(timer);
    timer = setTimeout(syncCurrent, 100);
  };
  window.addEventListener('scroll', schedule, {passive:true});
  window.addEventListener('pageshow', schedule);
  window.addEventListener('hashchange', schedule);
  let resizeTimer;
  window.addEventListener('resize', () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(onResize, 100);
  });
  schedule();
}

if (CSS.supports('scroll-target-group: auto') && CSS.supports('selector(:target-current)')) {
  trackReadingPosition(() => {
    setCurrent(document.querySelector('.sidebar a:target-current'));
  });
} else if ('IntersectionObserver' in window) {
  const syncCurrent = () => {
    const line = document.documentElement.clientHeight * .35;
    let current = entries[0]?.link;
    for (const {link, heading} of entries) {
      if (heading.getBoundingClientRect().top > line) break;
      current = link;
    }
    setCurrent(current);
    for (const {link} of entries) link.classList.toggle('target-current', link === current);
  };
  let observer;
  const observeHeadings = () => {
    observer?.disconnect();
    const cutoff = Math.round(document.documentElement.clientHeight * .65);
    observer = new IntersectionObserver(syncCurrent, {rootMargin:`0px 0px -${cutoff}px`});
    for (const {heading} of entries) observer.observe(heading);
  };
  observeHeadings();
  trackReadingPosition(syncCurrent, () => {
    observeHeadings();
    syncCurrent();
  });
}
"""


def render_trade_table(headers, rows, cls="", *, label=None, row_headers=False):
    head = "".join(f'<th scope="col">{escape(str(item))}</th>' for item in headers)
    rendered_rows = []
    for row in rows:
        rendered_cells = []
        for index, cell in enumerate(row):
            if row_headers and index == 0:
                rendered_cells.append(f'<th scope="row">{cell}</th>')
                continue
            if isinstance(cell, dict):
                cell_text = cell.get("html", cell.get("text", ""))
                style = cell.get("style", "")
                css_class = cell.get("class", "")
                class_attr = f' class="{css_class}"' if css_class else ""
                style_attr = f' style="{style}"' if style else ""
                rendered_cells.append(f"<td{class_attr}{style_attr}>{cell_text}</td>")
            else:
                rendered_cells.append(f"<td>{cell}</td>")
        rendered_rows.append("<tr>" + "".join(rendered_cells) + "</tr>")
    if not rendered_rows:
        rendered_rows.append(f'<tr><td class="table-empty" colspan="{max(1, len(headers))}">暂无数据</td></tr>')
    table_label = escape(label or "、".join(str(item) for item in headers[:3]))
    return (
        f'<div class="table-scroll" tabindex="0" role="region" aria-label="{table_label}">'
        f'<table class="{cls}"><caption class="visually-hidden">{table_label}</caption><thead><tr>{head}</tr></thead>'
        f'<tbody>{"".join(rendered_rows)}</tbody></table></div>'
    )


def render_trade_page(*, companies, run_date, compare_pill, overview, overview_note, method_text, sections):
    title = "电力交易出清分析报告"
    links = "".join(f'<li><a href="#{escape(name)}">{escape(name)}</a></li>' for name in companies)
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>{title}</title>
  <link rel="icon" href="data:,">
  <style>{_REPORT_CSS}</style>
</head>
<body>
<a class="skip-link" href="#总览">跳到报告总览</a>
<nav class="sidebar" aria-label="目录导航">
  <ul><li><a href="#总览">总览</a></li>{links}<li><a href="#方法说明">方法说明</a></li></ul>
</nav>
<main class="wrap">
  <header class="report-header" id="report-top" tabindex="-1">
    <h1>{title}</h1>
    <div class="meta"><span>运行日期：{escape(run_date)}</span><span class="pill">{escape(compare_pill)}</span></div>
    <div class="report-actions"><button type="button" id="print-report">打印报告</button></div>
  </header>
  <h2 id="总览" tabindex="-1">总览</h2>
  {overview}
  <p class="card note">{overview_note}</p>
  {"".join(sections)}
  <h2 id="方法说明" tabindex="-1">方法说明</h2>
  <section class="method" aria-labelledby="方法说明">
    <p>{method_text} 报价单取自“运行补偿”页各机组出力段报价，量价匹配按出清电量 ÷ (1 - 厂用电率) 得到机端出力后逐小时判断，连续相同报价段合并判断。新能源单元海风、鮀莲、归湖仅展示电量、价格、偏差和收益，不做报价单与量价匹配。收益测算标签只作为数据块来源，不作为机组名称展示。</p>
  </section>
  <a class="back-to-top" href="#report-top">返回顶部</a>
</main>
<script>{_REPORT_NAV_JS}
document.getElementById('print-report').addEventListener('click', () => window.print());
</script>
</body>
</html>"""
