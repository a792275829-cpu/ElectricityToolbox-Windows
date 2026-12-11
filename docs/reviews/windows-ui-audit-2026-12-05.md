# 界面与交互体验复核（代码级）

日期：2026-12-05

## 范围与方法

- 基线：工作区当前态（含未提交改动），不区分已提交与未提交。
- 覆盖四类载体：Tk 工具箱 16 个工具页与共享组件、Tauri 外壳前端与更新窗口、500kV 断面分析的 3 个 Web 工具页与区域电价曲线、`toolbox_trade_html.py` 生成的报告页。
- 方法：静态代码审查。结论限于可从代码验证的事实——样式来源是否统一、控件创建与状态分支、异常文案、事件绑定、焦点与键盘路径、加载与错误态。**未做真机渲染截图**，因此不含像素级观感判断；"视觉一致性"结论只针对样式定义来源是否同源、硬编码色值是否散落。
- 与既有评审的关系：`windows-ui-review-2026-11-29`、`windows-ui-pilot-2026-11-30`、`windows-ui-rollout-2026-12-01` 已完成一轮改版并在真机验证过布局与整页滚动。本文档不重复这些已验收项，只记录该轮之后仍残留或新引入的问题。

## 结论摘要

跨载体的问题大多收敛到两条根因：

1. **同一套品牌色与字号在六个界面里各写一份，没有单一事实源。** 改主题要改六处，其中两个 500kV 编辑器完全没有变量，换肤无从同步。
2. **错误提示没有分级。** 成功与失败共用同一条提示、同一种配色；多处把 `str(exc)` 原样弹给用户，OS 与 Tcl 的英文原文会直接出现在对话框里。

优先级：**P0** 影响数据安全或使功能不可用；**P1** 明显影响日常操作效率或易出错；**P2** 一致性与打磨。

| 级别 | 数量 | 编号 |
| --- | --- | --- |
| P0 | 1 | C1 |
| P1 | 11 | A1 A2 B1 B2 C2 C3 C4 C5 C6 C7 D1 |
| P2 | 17 | G1 G2 A3 A4 A5 A6 A7 B3 B4 C8 C9 C10 C11 C12 C13 C14 C15 |

---

## G. 跨载体共性

### G1（P2）品牌色在六处独立定义，无单一事实源

| 位置 | 形式 |
| --- | --- |
| `电力工具箱/toolbox/ui/theme.py:10-16` | Python 常量 `BACKGROUND`/`TEXT`/`ACCENT`/`BORDER` |
| `desktop/src/style.css` | 全文字面量 `#172b36` `#005d72` `#a13b1c` |
| `toolbox_trade_html.py:7-10` | `:root` 变量 `--ink` `--accent` `--line` |
| `500kV断面分析/tools/anchor_calibrator/styles.css:1` | `:root` 变量 `--focus:#005d72` |
| `500kV断面分析/tools/topology_editor/style.css` | 50 个 hex 字面量，**0 个 `var()`** |
| `500kV断面分析/tools/layer_review/styles.css` | 17 个 hex 字面量，**0 个 `var()`** |

`region_curves.css` 另有一套，依赖 `build_500kv_map_html.py:766-780` 的 `:root`。

- 影响范围：全部界面。
- 具体表现：改一次主题色需要同步六个文件；`topology_editor` 与 `layer_review` 因为没有变量，无法与另两个同族工具同步换肤。
- 建议：以 `anchor_calibrator` 的 8 个变量为起点，把三个编辑器收敛到同一组 `:root`；Tk 侧保持常量，Web 侧统一走变量。

### G2（P2）基准字号在六个界面间为 13 / 14 / 14 / 16 / 17 px

- `topology_editor/style.css:1` `font-size:17px`
- `layer_review/styles.css:1` `font:14px`
- `anchor_calibrator/styles.css:2` `font:14px`
- `region_curves.css` `body{font-size:var(--font-body)}` = 13px
- `toolbox_trade_html.py` `font:1rem/1.6` = 16px
- `desktop/src/style.css` `font:14px/1.55`

- 影响范围：全部 Web 载体。
- 具体表现：`topology_editor`（17px）与其同族的 `layer_review`、`anchor_calibrator`（14px）并排切换时字号差 3px，是同族工具里最明显的一处。
- 建议：三个 500kV 编辑器统一到 14px；报告页保持 16px（阅读型产物，单独一档）。

---

## A. Tk 工具箱（16 个工具页与共享组件）

### A1（P1）四个控件类型未主题化，与圆角控件混排

`theme.py` 的 `configure_theme` 配置了 `TFrame` `TLabel` `TButton` 系列 `TEntry` `TLabelframe` `TRadiobutton` `TCheckbutton` `Treeview` `TProgressbar` `TSeparator` `TScrollbar`，以及 `Text`/`Listbox` 的 `option_add`，但**没有 `TCombobox`、`TSpinbox`、`TNotebook`、`TMenubutton`**。这些控件确实在用：

| 控件 | 位置 | 场景 |
| --- | --- | --- |
| `ttk.Spinbox` | `pages.py:987`、`pages.py:993` | 广东数据更新页"滚动训练月数""预测天数" |
| `ttk.Notebook` | `market_editor.py:41` | 市场情况补录的"日前市场／实时市场"页签 |
| `ttk.Combobox` | `toolbox_log_console.py:327` | 日志控制台的历史记录选择 |
| `ttk.Menubutton` | `widgets.py:130` | 多结果时的"打开结果"菜单 |

- 影响范围：广东数据更新、市场情况补录、所有页面的日志控制台与结果入口。
- 具体表现：这些控件落回 clam 默认外观（灰底、方角、细边框），与同页的圆角 `TEntry`／`TButton` 并排时明显不是一套。日志控制台和"打开结果"是每天都会看到的区域。
- 建议：在 `configure_theme` 里补这四类样式，圆角可复用现有的 `_rounded_element`。

### A2（P1）数值输入非法时把 Tcl 英文原文弹给用户

- 位置：`pages.py:1125-1128`
  ```python
  except (ValueError, tk.TclError) as exc:
      messagebox.showerror("参数无效", str(exc), parent=self)
  ```
- `training_months` / `forecast_days` 是 `tk.IntVar`（`pages.py:943-944`）。用户在 Spinbox 里输入非数字时 `IntVar.get()` 抛 `TclError: expected integer but got "..."`，原文直接进对话框。
- 同一份输入在页内回调里已有正确处理：`pages.py:998-1010` 的 `update_forecast_scope` 捕获 `(ValueError, tk.TclError)` 后设置"选择有效运行日期和 1 至 15 个预测日。"
- 影响范围：广东电价预测页。
- 具体表现：同一个非法输入，页内提示是中文、弹窗是英文，两套反馈并存。
- 建议：`start_prediction` 复用 `update_forecast_scope` 的中文文案，或把 `IntVar` 换成 `StringVar` 后显式校验。

### A3（P2）目录与文件异常把系统原文弹给用户，且与页内提示重复

- `pages.py:1050` `except (ValueError, OSError)` → "目录无效" + `str(exc)`。`OSError` 会带 `[WinError 5] 拒绝访问` 这类系统文本。
- `pages.py:707` `except Exception` → "文件校验失败" + `str(exc)`。而 `apply_selected_paths`（`pages.py:649-657`）在抛出前已经把同样的文字写进页内 `summary_var`，弹窗是重复反馈；`except Exception` 还会把编程错误一并当成用户输入问题。
- 影响范围：集团每日上传页、广东数据更新页。
- 建议：页内已有摘要时不再弹窗；`OSError` 统一映射为中文（权限不足／路径不存在）。

### A4（P2）更新窗口安装阶段点关闭完全无响应

- 位置：`desktop/python/update_ui.py` 的 `dismiss()`
  ```python
  def dismiss(self):
      if self.installing:
          return
  ```
- 影响范围：软件更新窗口。
- 具体表现：进入安装准备／提交后，用户点窗口关闭按钮、按 Esc 或点"关闭"都没有任何反应（按钮本身已 disabled，但窗口 X 与 Esc 仍是活的），无法判断是卡住还是设计上禁止。
- 建议：`installing` 时给一次明确提示（"正在安装，为避免损坏请勿关闭"）。

### A5（P2）更新窗口非模态，安装期间主窗口仍可操作

- `update_ui.py` 全文没有 `grab_set`，只用了 `transient(controller.app)`。
- 影响范围：软件更新流程。
- 具体表现：下载与校验期间主窗口仍可交互，用户可以继续启动任务或改配置，与"正在准备退出交接"的状态并存。
- 建议：进入 `installing` 后 `grab_set` 并禁用主窗口操作，或在状态里明确提示"请勿操作工具箱"。

### A6（P2）诊断面板的重新检测在界面线程同步执行

- `ui/diagnostic_center.py:103` `self._render(DiagnosticReport(cached_environment_checks(self.paths, force=True)))` 无线程封装。
- `diagnostics.py:344-352` 的 `cached_environment_checks` 直接调 `diagnose_environment`（`diagnostics.py:238`），后者同步完成 17 项工具文件访问检查（`diagnostics.py:288-306`）、Node 探测、`shutil.disk_usage` 与 `os.access`。
- 影响范围：诊断面板。
- 具体表现：点击重新检测期间界面无响应；工具目录在网络盘或慢盘上时停顿明显。
- 建议：把 `force=True` 的重跑放进线程，完成后回主线程渲染。

### A7（P2）视口容器对每个页面实例绑五个全局事件

- `ui/viewport.py:33-38` 给 toplevel 绑 `<Configure>` `<Map>` `<Unmap>` `<MouseWheel>` `<FocusIn>`；`_reveal_focus` 在每次 FocusIn 做 4 次 `winfo_root*` 加 2 次 `xview`/`yview` 调用。
- 影响范围：全部 16 页的焦点切换。
- 具体表现：页面实例多时焦点切换有额外开销。同一文件里对滚轮冲突的处理（`_scroll` 对自带 `yview` 的控件放行）是正确做法，可保留。
- 建议：确认页面实例是否复用同一 Viewport；若每页一个实例，改为单例绑定。

---

## B. Tauri 外壳前端

`desktop/src/main.tsx` 只在出错时渲染内容（`style.css` 注释："Tk owns the normal application UI"），正常情况下 webview 是空白的。因此这个载体只有错误兜底面，不适用常规 Web 页面标准。

### B1（P1）启动期无加载态，webview 白屏

- `main.tsx:10-14`：组件正常时返回空 Fragment，只有 `error` 非空才渲染；`call("ping")`（第 11 行）是异步的。
- 影响范围：每次启动。
- 具体表现：后端起 Python 服务期间 webview 纯空白，用户无法区分"正在启动"与"已经卡死"。
- 建议：加一个最小的"正在连接工具箱…"加载态（带 `aria-live`），或在 ping 成功前隐藏窗口。

### B2（P1）错误页只有一个按钮，失败时覆盖根因

- `main.tsx:19`：按钮调 `native_activate`，`.catch((e) => setError(String(e)))` 直接覆盖 `error`。
- 影响范围：启动异常与后端断连。
- 具体表现：若"返回工具箱"也失败，用户看到的是第二条错误，最初的连接异常（真正的根因）丢失；且没有重试入口，只能重启进程。
- 建议：保留首条错误并追加第二行；增加"重试连接"按钮重新 `call("ping")`。

### B3（P2）`backend-error` 事件可能漏掉首条

- `main.tsx:11-12`：`void call("ping")` 与 `listen("backend-error", ...)` 并发启动，`listen` 注册本身是异步的。
- 影响范围：启动竞态窗口内。
- 具体表现：若后端在监听生效前就发出 `backend-error`，该事件丢失，只能靠 ping 的 reject 兜底。
- 建议：先 `await listen` 注册完成再发 ping。

### B4（P2）错误面与工具箱主题不同源

- 见 G1。`desktop/src/style.css` 用字面量色值，与 `theme.py` 常量、`toolbox_trade_html.py` 的 `:root` 各自一份。

---

## C. 500kV 断面分析（3 个 Web 工具页、区域曲线、断面地图）

### C1（P0）离线校对页的导出／导入按钮可能静默缺失，校对成果被困在 localStorage

- `tools/build_layer_review_html.py:29-33` 用四处 `html.replace(...)` 改写 `index.html`：样式链接、底图 `src`、在 `<button id="fit"` 前插入 `#export`／`#import`、插入说明文字、替换脚本块。**没有任何命中断言。**
- `tools/layer_review/offline.js` 末尾顶层执行 `document.querySelector('#export').onclick = ...` 与 `document.querySelector('#import').onchange = ...`。
- 影响范围：离线版节点校对页的全部用户。
- 具体表现：任一锚点文本变化都会静默降级——
  - 样式替换未命中 → 离线页仍引用 `/styles.css`，`file://` 下样式全丢；
  - 底图替换未命中 → 底图裂图；
  - 导出／导入未命中 → `#export` 为 `null`，顶层抛 `TypeError`（`window.reviewStore` 在此之前已赋值，页面仍能用），但**导出能力消失**，而页面文案恰恰要求"请定期导出 JSON 备份"。此时校对记录只存在于该浏览器的 localStorage，换浏览器或清缓存即丢失。
- 建议：把锚点替换改为带断言（未命中即报错退出，不产出文件）；或把导出／导入按钮直接写进 `index.html`，服务版用 CSS 隐藏。

### C2（P1）三个编辑器里两个没有主题变量

| 文件 | hex 字面量 | `var()` | `:root` | `color-scheme` |
| --- | --- | --- | --- | --- |
| `topology_editor/style.css` | 50 | 0 | 无（仅字体） | 无 |
| `layer_review/styles.css` | 17 | 0 | 无（仅字体） | 无 |
| `anchor_calibrator/styles.css` | 11 | 27 | 有（8 个变量） | `light` |
| `src/region_curves.css` | 16 | 45 | 有（字号变量） | 无 |

- 影响范围：三个编辑器的配色维护。
- 具体表现：`windows-ui-rollout-2026-12-01.md` 记录三个编辑器"使用统一的「适应底图」操作与工作台样式"，但变量化程度并不一致——只有 `anchor_calibrator` 能在 `forced-colors` 下重映射变量（`styles.css:17`），另两个在强制颜色模式下只改了焦点与选中描边。
- 建议：见 G1。

### C3（P1）`topology_editor` 的成功与失败提示视觉完全相同

- `app.js:26`：`const notice = text => { $('notice').textContent = text; }`
- `style.css`：`#notice{padding:9px 18px;background:#edf4fc;color:#345e83;min-height:37px}`，没有任何错误态样式。
- 全部 9 处失败分支（`app.js:51` `transaction`、`:199` `save`、`:295` `resolve`、`:300` 导入电价表、`:301` 导入备份、`:324` `updateBasemap`、`:337` `generate`、`:359` 导入底图、`:373` `autoLabel`）都走同一个 `notice(e.message)`，与"草稿已保存，可关闭页面。"这类成功提示同条同色。
- `#notice` 是 `role="status"`，读屏会把失败当普通状态播报。
- 影响范围：拓扑标注页的全部错误反馈。
- 具体表现：保存失败与保存成功看起来一样，用户需要读文字才能分辨。
- 建议：`notice` 增加 level 参数，错误用 `role="alert"` 加红色左边框，与报告页的 `.error` 样式一致。

### C4（P1）本机服务异常时用户看到英文 JSON／fetch 原文

- `app.js:41-44`：
  ```javascript
  const response = await fetch('/api/' + path, options), result = await response.json();
  if (!response.ok) throw new Error(result.error || '本机编辑服务不可用');
  ```
- 影响范围：拓扑标注页的全部接口调用。
- 具体表现：服务返回非 JSON（500 HTML、代理错误页）时 `response.json()` 抛 `SyntaxError`，网络不可达时抛 `TypeError: Failed to fetch`；两者都被上层 `catch(e){notice(e.message)}` 原样显示给用户。`result.error || '本机编辑服务不可用'` 这条中文兜底只在响应是合法 JSON 时才有机会生效。
- 建议：`api()` 内先判断 `response.ok` 与 `content-type`，非 JSON 时统一抛"本机编辑服务返回异常，请重启工具箱后重试"。

### C5（P1）`layer_review` 的图面取点完全没有键盘路径

- `tools/layer_review/app.js` 全文没有 `keydown` 监听，`#viewer` 也没有 `tabindex`；坐标只能在 `pointerup` 未移动时点击设置。
- 同族对照：`anchor_calibrator/app.js:53` 有数字键选候选、Enter 保存、N 下一个；`topology_editor/app.js:364` 有 Esc、Ctrl+S、Ctrl+Z。
- 影响范围：节点校对页。
- 具体表现：键盘用户无法完成校对；三个同族工具的键盘能力差异最大的就是这一页。
- 建议：给 `#viewer` 加 `tabindex` 与方向键微调（1px，Shift 为 10px），Enter 确认。

### C6（P1）`layer_review` 与 `anchor_calibrator` 在窗口 resize 时强制重置视图

- `layer_review/app.js` 末：`window.addEventListener('resize', fit)`
- `anchor_calibrator/app.js` 末：`window.addEventListener("resize", fit)`
- `topology_editor` 没有这个行为，只在 `load`／`setStep`／`generate` 时 `fit`。
- 影响范围：节点校对页、锚点校准页。
- 具体表现：用户放大到局部后，只要窗口尺寸变化（拖边框、切任务栏、输入法候选窗、DPI 变化）就回到全图，当前查看位置丢失。
- 建议：resize 时保持当前视图中心与缩放，只在首次布局时 `fit`；三个编辑器行为统一。

### C7（P1）区域曲线数值只能靠鼠标悬停读取

- `region_curves.js:370` 给命中区绑 `pointermove`／`pointerdown`／`pointerleave`；`#curveTooltip` 是 `pointer-events:none`（`region_curves.css`）。
- `#regionPriceChart` 标了 `role="img"` 加 `aria-label`，但曲线承载的是逐时点数值；页面唯一的文本替代是 `#curveRankList`（前 10 日均价）。
- 时间滑块本身键盘可达（`input[type=range]` 加 `aria-valuetext`，`region_curves.js:302-304`）。
- 影响范围：区域电价曲线视图。
- 具体表现：键盘与读屏用户能改时点但读不到数值；`role="img"` 也不符合这个 SVG 实际可交互的事实。
- 建议：为当前时点提供可聚焦的数值列表（可复用 `#curveRankList` 的结构），或让 tooltip 支持键盘聚焦触发。

### C8（P2）`anchor_calibrator` 用 innerHTML 拼接 OCR 节点名

- `app.js:13`：`button.innerHTML = \`${node.name}<span class="status">${statusText[pos?.status] || "待处理"}</span>\``
- `node.name` 来自 OCR 与匹配结果。`topology_editor` 与 `layer_review` 都用 `textContent`／`createElement`。
- 影响范围：锚点校准页的节点列表。
- 具体表现：名称含 `<` 或 `&` 时破坏 DOM；与另两个编辑器的写法不一致。
- 建议：改用 `textContent` 加 `appendChild`。

### C9（P2）`layer_review` 搜索无防抖且每键全量重建

- `app.js:6` `renderList()` 直接挂在 `#search` 的 `oninput` 上；每个节点做一次 `JSON.stringify([n.name, n.base, n.tiles, n.strong, n.weak])` 再 `toLowerCase().includes()`，然后 `list.replaceChildren()` 重建全部按钮。
- 影响范围：节点校对页的搜索。
- 具体表现：节点数越多，输入越卡。
- 建议：搜索键加 120ms 防抖；预先缓存每个节点的可搜索字符串。

### C10（P2）加载态与错误态写在无 `aria-live` 的元素里

- `layer_review/index.html`：`<p id="summary">正在加载…</p>` 无 `role`；失败时 `app.js` 末 `$('#summary').textContent = e.message`。
- `anchor_calibrator` 把错误写进 `#saveState`（`role="status"`，会播报）。两者不一致。
- 建议：`#summary` 加 `role="status"`，错误时改 `role="alert"`。

### C11（P2）`topology_editor` 样式表是两轮叠加，前一轮规则已失效但未清理

`style.css` 共 47 行，前 3 行是压缩的旧版规则，后段是本轮追加的工作台样式：

| 旧规则 | 被覆盖为 |
| --- | --- |
| `main{grid-template-columns:clamp(340px,27vw,460px) minmax(300px,1fr) clamp(280px,22vw,360px)}`（第 1 行，三列） | `main{...两列}` + `main.hasSelection{...三列}`（第 13-14 行） |
| `@media(max-width:1100px){main{310px 1fr 270px}}`（第 1 行） | `@media(max-width:1100px){main{两列}main.hasSelection{三列}}`（第 22 行） |
| `@media(max-width:900px){#inspector{max-height:35vh}}`（第 2 行） | `main.hasSelection #inspector{max-height:40vh}`（第 23 行） |

两套断点并存：旧的 1100／900／600，新的 900／600 加 `max-height:620px`。

- 影响范围：拓扑标注页的栅格维护。
- 具体表现：后续改栅格容易改到被覆盖的那条，改完不生效且不易发现。
- 建议：清理已失效规则，统一断点阈值。

### C12（P2）断面页的整套深色主题不可达

- `build_500kv_map_html.py:766-775` 把深色定义为默认变量，`:777-791` 与 `:1040-1095` 用 `body[data-theme="light"]` 覆盖。
- 但 `:1229` 硬编码 `<body data-theme="light">`，且 `tests/test_build_500kv_map_html.py:208` 断言页面里**没有** `id="themeToggle"`。
- 后果：深色变量与 4 条 `body:not([data-theme="light"])` 规则（`:1018-1023`）永不生效；`region_curves.css:98` 的 `body[data-theme=dark] #nodePriceTooltip` 也永不匹配（属性值从不等于 `"dark"`）。
- 影响范围：断面地图与区域曲线的维护。
- 具体表现：约 40 条深色规则是死代码，容易让人误以为页面有深色适配。
- 建议：二选一——删掉不可达的深色规则，或补一个真实的主题开关。若保留，至少把 `body[data-theme=dark]` 改成 `body:not([data-theme="light"])`。

### C13（P2）`region_curves` 的排版规则是全局 body 级

- `region_curves.css`：`:root{--font-ui:12px;--font-body:13px;...}` 与 `body{font-size:var(--font-body);line-height:1.5}`。
- 这些样式被 `region_curve_view.py` 内联进同一个 500kV 文档，作用域是整个页面（地图与侧栏也在内），不是 `.region-price`。
- 影响范围：500kV 断面页的整体排版。
- 具体表现：多个视图各自设 `body` 字号时由注入顺序决定胜负。
- 建议：把字号变量与 `body` 规则限定到 `.region-price`／`.analysis-views` 下。

### C14（P2）同一页面混用两套对话框

- `topology_editor` 自带 `<dialog>`（`connectionDialog`、`pricesDialog`），但删除（`app.js:270`）、清理缺失节点（`:274`）、导入备份（`:301`）、重新排版（`:334`）、更换底图（`:355`）、放弃修改重新加载（`:362`）共 6 处用原生 `confirm()`。
- `layer_review` 用 `confirm()`／`alert()`（`app.js` 的 `select`、`offline.js` 的导出导入）。
- 影响范围：拓扑标注页、节点校对页。
- 具体表现：原生弹窗阻塞、不可样式化，焦点与键盘行为与 `<dialog>` 不同；同一工具内两种体系并存。
- 建议：统一到 `<dialog>`，至少同一工具内不混用。

### C15（P2）离线校对页体积与输出策略

- `build_layer_review_html.py:30` 把 `接线图.png`（16 MB）base64 内嵌成单文件，产物约 21 MB；底图无法被浏览器缓存，每次打开都要重新解码。
- 默认输出到 `~/Downloads/500和220kV节点校对平台.html`，且 `parser.error` 拒绝覆盖同名文件。
- 影响范围：离线校对页的分发。
- 具体表现：首屏解析成本随底图线性增长；用户会不断堆积同名副本。
- 建议：改为同目录输出 `image.png` 加相对引用（离线仍可用），或增加 `--force` 覆盖并保留默认防覆盖。

---

## D. HTML 报告产物

### D1（P1）打印时宽表会被裁切

- `toolbox_trade_html.py:112-119` 的 `@media print` 把 `.table-scroll` 设为 `overflow:visible`、取消 `thead` sticky。
- 但 `table{inline-size:100%}`（第 75 行）且 `th,td{...white-space:nowrap}`（第 76-79 行）；没有 `@page{size:landscape}`、没有打印缩放、没有分页规则。
- 影响范围：出清分析报告的打印与导出 PDF。
- 具体表现：列多的明细表在 A4 纵向必然超出纸宽被裁掉；`overflow:visible` 让被裁部分在屏幕预览时也看不出来。
- 建议：打印时对 `.detail-table` 缩小字号并允许换行，或在打印样式里提示改用横向纸张。

### 正面参照

报告页是六个界面里唯一做全了以下几项的载体，可作为其他页面的参照：skip-link、sticky 目录导航、`role="region"` 加 `tabindex` 的可滚动表格、`forced-colors` 下的变量重映射、`@media print` 适配，以及用 `CSS.supports` 做特性检测后回退到 `IntersectionObserver` 的目录高亮（`_REPORT_NAV_JS`）。

---

## 未验证与边界

- 未做真机渲染与截图，"视觉一致性"结论限于样式定义来源，不含像素级观感。
- 未运行 GUI／联网测试，未执行任何真实写入、登录或上传。
- 未验证 `A7` 中 Viewport 是否每页一个实例（需看页面装配代码）。
- 未验证 `C1` 的锚点替换在当前 `index.html` 下是否全部命中；结论是"缺少断言，因此命中失败会静默降级"。
- 未统计 `C9` 的实际节点数，结论基于代码路径。
- 生产登录、真实上传、在线写入与安装包均未实测。


---

## 落实复核（2026-12-05）

| 编号 | 当前处理 |
| --- | --- |
| G1、G2、C2、B4 | 三个接线图编辑器共用颜色变量、强制颜色映射和 14px 基准字号。启动兜底页也使用语义变量。Tk 和自包含报告各自保留本地主题定义，报告保持 16px。 |
| A1、A2、A3 | 补齐四类 Tk 控件样式，预测整数校验指出具体字段；集团上传文件校验在页内提示，目录异常按原因显示中文。 |
| A4、A5、A6 | 更新窗口说明安装进度，安装准备与提交期间拦截主窗口交互，失败时恢复；手动重新检查在后台执行。 |
| A7 | 复核确认 16 个工具页共用主视口，右栏有独立滚动容器。保留当前绑定。 |
| B1、B2、B3 | 正常启动直接打开 Tk，兜底 WebView 只在故障时建立。兜底页注册错误监听后再探测，等待期间显示连接状态，保留初次错误并可重试连接；进程已退出时仍需重新打开工具箱。 |
| C1、C3、C4 | 离线生成校验模板锚点，失败时保留现有文件；拓扑保存及服务异常采用分级状态和中文提示。 |
| C5、C6、C7 | 校对图支持方向键移动准星、Enter 取点、Esc 取消；三个图面的窗口变化保留视图中心与缩放；当前电价用可聚焦的数值列表呈现。 |
| C8、C9、C10 | OCR 名称作为文本显示；校对搜索缓存索引并防抖；加载通过状态区播报，失败通过警报区播报。 |
| C11、C12、C13 | 合并拓扑编辑器栅格断点，保留断面地图浅色主题并去除不可达深色分支，将曲线排版限定于分析区域和提示框。 |
| C14、C15 | 编辑器共用页内确认框。离线版继续分发单个 HTML，默认拒绝覆盖，显式 `--force` 可更新同名文件。 |
| D1 | A4 横向打印，宽表允许折行、保留全部列，跨页重复表头。 |

验证使用隔离数据，包括源码启动自检、Tk 后台诊断与更新窗口测试、Edge 运行时和 A4 PDF 回读。PDF 样本包含 90 行、22 列，输出 7 页，全部单元格可读回，表格续页有表头。正式安装升级及生产数据流程未运行。
