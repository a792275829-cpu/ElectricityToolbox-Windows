# 500kV断面分析

广东 500kV 节点电价清洗、断面识别与交互式拓扑网页生成模块。工具箱界面操作见 [Windows 使用指南](../../../docs/windows-user-guide.md#5-500kv断面分析)，Rust Excel 加速与环境变量见 [架构与后端参考](../../../docs/architecture.md#3-rust-后端边界与回退口径)，测试入口见 [开发与维护流程](../../../docs/maintenance.md#统一测试与文档校验入口)（`--group section`）。

## 核心逻辑与数据口径

1. **白名单与别名**：从内置 `node_topology.md` 的已确认连线端点生成 500kV 节点白名单；同一拓扑节点在源表中存在多条记录时按时点取算术平均。
2. **断面判定**：相邻节点价格反向变化、两端价差严格超过阈值（默认 `80 元/MWh`）且全天累计至少 4 个时点。
3. **单文件离线产出**：清洗与断面明细在临时目录完成并自动清理，原始工作簿不修改；每份输入直接在输出目录生成单文件 `原数据文件名_500kV分析.html`（数据与脚本全内嵌，离线可用）。
4. **潮流与区域电价视图**：
   - 潮流分析支持 00:00–23:45 共 96 格时间轴、低价→高价双箭头方向推断（同价/缺失隐藏动效）、节点搜索与断面排序（严重度 / 最大价差 / 累计时点）。
   - 区域电价分析按「大区 → 市 → 节点」三级联动勾选、支持单节点曲线显隐、改色、CSV 导出（仅导出可见曲线）与日均价 Top10 正/倒序排名（有效时点算术平均，缺失不记零，全缺失不入榜）。
5. **行政分类**：固化在 `src/node_city_catalog.py`（含已确认节点：徐闻开关站→湛江、玄陆升压站→汕尾、铜鼓电厂→江门、阳西A厂→阳江）。阳西A厂虽暂无接线边仍纳入电价清洗与曲线菜单，缺失电价显式显示“暂无电价”，不合并到阳西厂/B厂/C厂；未知节点单列“未分类／待确认”。

## 目录结构

```text
modules/analysis/section_analysis/
├── run_500kv_analysis.py        # 批处理 CLI 入口
├── node_topology.md             # 节点白名单与断面拓扑（REQUIRED_RUNTIME_ASSETS，不可移动/改格式）
├── wiring_diagram.png           # 节点定位底图
├── src/                         # 清洗、分析、网页生成与区域分类源码
├── data/                        # 已确认节点坐标与定位候选数据
├── tools/                       # 节点位置校准与本机 HTML 拓扑标注资源
├── tests/                       # 模块单元测试
└── local_data/                  # 本机原始数据及中间产物（Git 忽略）
```

## 命令行运行

```powershell
# 批量分析（可传多个 Excel，每份输出一个 *_500kV分析.html）
.venv/Scripts/python.exe "modules/analysis/section_analysis/run_500kv_analysis.py" `
  --output-root "$env:USERPROFILE/Downloads" `
  --threshold 80 `
  D:/样本/日前节点电价查询.xlsx

# 独立窗口入口
.venv/Scripts/python.exe "modules/analysis/section_analysis/src/run_500kv_blockage_gui.py"
```

## 区域节点分类准备

按「珠三角（9市）／粤东（4市）／粤西（3市）／粤北（5市）」生成三级分类（默认输出到 `local_data/区域节点分类/500kv_node_regions.json` 与核对清单，支持 `--output-dir`）：

```powershell
.venv/Scripts/python.exe "modules/analysis/section_analysis/src/classify_500kv_nodes.py" D:/样本/广东500kV节点按市分类.xlsx
```

读取来源表的“各市节点名单”和“补充节点待核验”，仅使用主表或已核对别名归类；地市冲突、待核验或无法匹配时单列，不从接线片区标题或邻接关系推断行政归属。

## 拓扑标注与位置校准

- **浏览器拓扑编辑**（`tools/topology_editor/`，入口为工具箱“500kV断面分析 → 浏览器编辑”）：
  - 由 `shared/section/topology_web.py` 提供本机 HTTP 服务（禁止 `file://` 打开），不引入 Node 或外部 CDN；节点库、同步、校验、预检、简图生成与底图管理分别复用 `shared/section/topology.py` 与 `shared/section/basemap.py`。
  - 数据契约：`map_anchor` 为底图像素坐标，`anchor` 为分析图坐标，`diagram_manual` 保护简图手动布局，`manual` 标记手工补录的真实中转站；`base_map` 仅存原图尺寸与内容摘要（不存本机绝对路径），图片按摘要落盘并通过会话令牌提供 HTTP 读取。
  - **手工中转站与分析排除规则**：手工补录的真实中转站无电价时保留在拓扑与坐标展示中，导出电价表跳过该行且不补零，也不会自动跨越无价中转站推导线路；仅同名同电压（500/220kV）且无歧义匹配时自动转正为普通电价节点。离线结果页同步披露可计算与缺价未计算线路明细。
  - **检查并应用、自动恢复与快捷键**：顶部「检查并应用」始终可用，展示阻塞、警告、可计算统计与基线差异；编辑停止约 3 秒后自动写入独立恢复副本（不覆盖正式草稿或已应用快照）。支持三种连线模式（普通／链式／固定起点）、一键核对与常用快捷键（`Space` 临时平移、`C` 连线、`N` 下一待办、`Enter` 接受/确认、`F`/`L` 适应与定位、`Ctrl+S`/`Ctrl+Z`/`Ctrl+Shift+Z`）。
  - **自动初标与快审**：支持 30 站（默认）、100 站与全部未标注范围，后台异步执行并支持随时查询进度与取消；按规则分级（高可信／需复核／存在冲突／未识别），未经视觉复核的候选首版保守仅走人工快审，批量确认原子提交且支持一次撤销。
  - 原有线路 `reviewed` 默认未确认，生成与分析过滤未标注/未确认关系；多价格变体共享物理标点但不复制电气连接；JSON 备份携带 `base_map_image` 并在导入时校验摘要与尺寸，保存沿用版本并发检查。
- **节点位置校准服务**：

```powershell
.venv/Scripts/python.exe "modules/analysis/section_analysis/tools/run_500kv_anchor_calibrator.py"
```

读取 `wiring_diagram.png`、`data/500kv_node_position_candidates.json` 与 `data/500kv_node_positions.json`；重新从 OCR 生成候选需提供 `local_data/ocr-records.json`（或环境变量 `SPOTMAP_OCR_DATA`）并安装可选依赖 `opencv-python`。
