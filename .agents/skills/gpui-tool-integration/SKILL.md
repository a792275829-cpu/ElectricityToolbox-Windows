---
name: gpui-tool-integration
description: Checklist for adding or modifying any of the 16 GPUI desktop tool pages, service catalog contracts, payload bundling rules, and structure documentation.
---

# GPUI 工具页全链路接入与改动清单

架构与三层协议见 [docs/architecture.md](../../../docs/architecture.md#1-三层架构与任务协议)，完整工具映射见 [docs/project-structure.md](../../../docs/project-structure.md#工具页--业务目录)。

## 1. 端到端核对链路

新增或修改工具页时，按以下顺序逐层核对，避免“源码能跑但安装版缺失或表单不同步”：

1. **目录与表单契约**：
   - `core/toolbox/tool_metadata.py`（注册 `ToolMetadata("<tool_id>", ...)`）
   - `core/toolbox/service_catalog.py`（表单字段定义）与 `page_contracts.py` / `tool_contracts.py`
   - `core/toolbox/commands.py` / `workflows.py`（业务脚本调度）
2. **GPUI 前端页面**：
   - `desktop/gpui/src/main.rs`（`TOOL_IDS` 常量与路由）
   - `desktop/gpui/src/view.rs` / `forms.rs` / `market.rs` / `wps.rs` / `system.rs`
3. **安装包载荷收录**：
   - 公共共享 Python 模块统一放在 `shared/` 子包下（禁止根目录散落 `.py` 文件）。
   - `packaging/common/prepare_payload.py` 的 `MODULE_DIRECTORIES` 包含 `core`、`shared`、`modules`；固定模板/静态资源加入 `REQUIRED_RUNTIME_ASSETS`。
4. **文档同步**：
   - 同步更新 [docs/project-structure.md](../../../docs/project-structure.md#工具页--业务目录) 的工具映射表。

## 2. 必跑验证

```powershell
.venv\Scripts\python.exe tools\run_tests.py --group desktop --compact
.venv\Scripts\python.exe -X utf8 tools\check_doc_links.py
Push-Location desktop/gpui; cargo test --locked; Pop-Location
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\start_source_test.ps1 -Smoke -QuietBuild
```

若改动了页面布局或交互控件，按 `visual-verification` Skill 截屏查看渲染效果。
