---
name: visual-verification
description: Render GPUI desktop pages, PDF reports, or HTML pages to PNG and visually inspect them after UI, layout, chart, or template changes. Skip for pure backend or non-visual CLI edits.
---

# 视觉验收工作流（GPUI / PDF / HTML）

仅在修改 **GPUI 桌面布局、主题样式、PDF 报表模板、HTML 拓扑/交易报告或截图渲染** 时启用；纯后端计算、解析逻辑与无界面脚本不硬加看图环节。

## 1. 渲染成品图到 `.toolbox/visual-checks/`

使用统一脚本 `tools/visual_check.py`（输出目录已 `.gitignore`）：

```powershell
# GPUI 指定工具页截屏（改过 Rust 代码时加 --build）
.venv\Scripts\python.exe tools\visual_check.py gpui --page market-table --build
.venv\Scripts\python.exe tools\visual_check.py gpui --page wps-writer --page market-report

# 市场日报等 PDF 逐页渲染为 PNG
.venv\Scripts\python.exe tools\visual_check.py pdf <输出.pdf> --max-pages 4

# 500kV 拓扑网页 / 电力交易 HTML 报告截屏
.venv\Scripts\python.exe tools\visual_check.py html <输出.html> --full-page
```

## 2. 看图自检清单

使用 `read_file` 打开生成的 PNG，逐项核对后再汇报完成：
1. **文字与控件**：无中文裁切、异常换行、按钮重叠、输入框被挤压或溢出容器。
2. **表格与图表**：表头对齐、数值列不折行错位、图例与坐标轴标签无遮挡。
3. **主题与留白**：明暗对比清晰、页边距与分段间距正常、无空白页或半截截断。

如发现视觉问题，修复后重新渲染对应页面并再次看图确认。
