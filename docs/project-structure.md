# 仓库结构地图

给维护用的结构速查：每个目录/模块边界、载荷收录规则与改动守则。架构细节见 [architecture.md](architecture.md)，开发与发布流程见 [maintenance.md](maintenance.md)。

## 一句话结构

Windows 桌面应用：Rust/GPUI 原生界面 + Rust 任务服务/Excel 原生后端 + Python 业务脚本 + 少量 Node。

```text
用户双击  →  desktop/gpui（Rust/GPUI 宿主与界面，toolbox-gpui.exe）
              └─ 默认启动 Rust 任务服务  native/price-xlsx → core/bin/toolbox-service.exe
                   ├─ service_history.rs → 用户数据目录 .toolbox/task_history.sqlite3
                   ├─ service_queue.rs → 排队、并发名额与资源互斥（Python 兼容服务对应 core/toolbox/tasks/scheduler.py）
                   ├─ service_catalog.rs、service_config.rs → 桌面初始化、偏好和日志导出
                   ├─ service_wps.rs、service_wps/legacy.rs → WPS 配置、旧映射转换与模板导入导出
                   ├─ service_files.rs、service_validation.rs → 工作表识别、文件匹配和任务预检
                   ├─ service_books.rs → 收益表日期、表名和只读查询缓存
                   ├─ service_diagnostics.rs、service_diagnostics/runtime.rs → 文件权限和 Windows 运行环境诊断
                   ├─ market.rs → 与 Excel 后端共享市场补录字段与预览计算
                   ├─ update_client.rs、update_client/ → 版本检查、增量路线、文件下载与缓存
                   ├─ service_adapter.rs → desktop/python/service_compat.py → core/toolbox/service.py + desktop_ui.py
                   └─ desktop/python/task_worker.py → modules/ 下各业务工具脚本
```

## 顶层目录

| 目录 | 作用 | 变动约束 |
| --- | --- | --- |
| `core/` | 后端服务、目录元数据、工作流与任务引擎（`toolbox/`）、原生服务产物（`bin/`）及业务回归（`tests/`） | 调整须同步 `service_catalog.py` 与 `desktop_ui.py` |
| `shared/` | 公共共享 Python 包，按领域拆分为 `auth/`、`excel/`、`native/`、`section/`、`trade/`、`wps/`、`common/` | 禁止在仓库根目录散落 `.py` 文件 |
| `modules/` | 全部业务工具，按领域归类为 `collectors/`、`analysis/`、`reports/`、`upload/` | 目录名由页面与服务硬引用，勿随意改名 |
| `desktop/` | GPUI 桌面应用（`gpui/`）、服务桥接与更新器（`python/`）、桌面测试（`tests/`） | 调整须同步打包路径、CI 与更新器 |
| `native/price-xlsx/` | Rust Excel 和业务后端、常驻任务服务、工作区初始化和更新助手。分别编译为 `toolbox-price-xlsx.exe` 与 `toolbox-service.exe` | 调整须同步消费者与打包规则 |
| `packaging/` | `windows/` 打包与依赖锁；`common/` 版本号与通用构建/布局迁移脚本 | 调整须同步构建与验收脚本 |
| `scripts/` | Windows 初始化、启动和 GPUI 源码调试脚本（`*.ps1` 与双击入口 `*.cmd`） | 增删须同步文档 |
| `tools/` | 统一测试入口（`run_tests.py`）、文档链接校验（`check_doc_links.py`）与发布辅助脚本 | CI 与日常验证直接调用 |
| `docs/` | 全部现行工程与用户文档，索引见 [docs/README.md](README.md) | 受 CI 白名单约束 |
| `.github/workflows/` | `windows-desktop.yml`（PR/主线校验）、`release.yml`（标签构建与发行） | 修改须同步 `docs/maintenance.md` |

版本与工具链单一事实源：`.python-version`、`.node-version`、`rust-toolchain.toml`、`packaging/windows/requirements.txt`（根目录 `requirements.txt` 仅转引前者）。

## `shared/` 公共包与载荷收录规则

公共 Python 模块统一组织在 `shared/{auth,excel,native,section,trade,wps,common}/` 下。收录逻辑位于 `packaging/common/prepare_payload.py` 的 `runtime_source`：

- 仓库根目录禁止散落独立 `.py` 文件（由 `test_maintenance_docs` 强校验）。
- 首层目录属于 `MODULE_DIRECTORIES`（`core`、`shared`、`modules`）→ 自动进载荷（跳过 `tests`/`docs`/`scripts-dev`、`test_*`、`.command` 及临时/锁文件）。
- 正式构建要求干净工作区且只导出 `git ls-files -c`；显式开发构建含未跟踪文件，仅供本地验证。

## 工具页 ↔ 业务目录

服务和 GPUI 界面共用 `core/toolbox/tool_metadata.py` 的工具清单（按 `tool_id`）及 `service_catalog.py` 的表单定义，`commands.py` / `workflows.py` 调度业务脚本。

修改表单或工具元数据后，运行 `.venv\Scripts\python.exe native/price-xlsx/generate_catalog.py`，更新 `native/price-xlsx/src/service_catalog.json` 并重新构建 Rust 服务。该文件只包含静态定义和占位符，Rust 在每次请求时解析实际默认值。`test_desktop` 检查目录同步，`test_rust_service` 对照两种后端的表单、匹配和任务准入结果。

| 页面 `tool_id` | 业务目录 | 入口脚本 |
| --- | --- | --- |
| `online-energy` | `modules/collectors/online_energy/` | `export_online_energy.py` |
| `wind-forecast` | `modules/collectors/wind_forecast/` | `wind_forecast_screenshot.py` |
| `market-table` | `modules/collectors/market_table/` | `update_market_table.py` |
| `spot-price` | `modules/collectors/spot_price/` | `update_spot_prices.py` |
| `transaction-info` | `modules/collectors/transaction_info/` | `update_transaction_info.py` |
| `power-benefit` | `modules/collectors/power_benefit/` | `update_power_benefit.py` |
| `power-adjust` | `modules/analysis/power_adjust/` | 原生 Rust/GPUI 两标签一体工作台（`native/price-xlsx/src/power_adjust/`）+ `fetch_power_adjust.py`（按缺失日期抓取）/ `export_templates.py` |
| `guangdong-price` | `modules/analysis/guangdong_price/` | `train_d1_forecast.py`（D+1~D+15 递推，可仅用历史供需） |
| `trade-analysis` | `modules/analysis/trade_analysis/` | `generate_electricity_report.py` |
| `section-analysis` | `modules/analysis/section_analysis/` | `run_500kv_analysis.py` + 浏览器拓扑编辑 |
| `daily-pdf-parser` | `modules/reports/daily_pdf_parser/` | `run_daily_pdf_parser.py` |
| `market-report` | `modules/reports/market_report/` | `run_market_report.py`，机组明细由 `native/price-xlsx/src/realtime_units.rs` 处理，全天量价、曲线和跨日核对分别见 `market_payload/full_day.rs`、`timeline.rs`、`reconcile.rs` |
| `report` | `modules/reports/daily_report/` | `scripts/` |
| `summary-upload` | `modules/reports/daily_pdf_parser/` + `modules/upload/energy_summary/` | 汇总表上传 |
| `group-upload` | `modules/upload/group_upload/` | `upload_daily_report.py` |
| `private-batch-upload` | `modules/upload/private_batch_upload/` | `scripts/upload-private-data.mjs`（Node），`scripts/batch-recovery.mjs` 负责断点与回读 |
| `wps-writer` | `modules/upload/wps_writer/` | `wps_operations.py` |

全部 17 个工具页面均由 `desktop/gpui/src/`（`view.rs`、`forms.rs`、`market.rs`、`wps.rs`、`power_adjust/`、`system.rs`）原生渲染。独立任务中心位于 `desktop/gpui/src/system/center.rs`，共用工具目录，通过 JSON-lines RPC 调用默认 Rust 服务或可选 Python 服务。

> `modules/analysis/section_analysis/node_topology.md` 属于 `prepare_payload.py` 的 `REQUIRED_RUNTIME_ASSETS` 运行时强依赖数据文件，不可移动或改写格式。

写入类高风险契约与针对性回归入口：

| 工具 | 契约与实现 | 回归测试 |
| --- | --- | --- |
| 市场表更新 | [日期与列映射](windows-user-guide.md#2-市场表更新)、[tool_contracts.py](../core/toolbox/tool_contracts.py)、[update_market_table.py](../modules/collectors/market_table/update_market_table.py) | [test_market_table_batch_write.py](../core/tests/test_market_table_batch_write.py) |
| 功率调整收益 | [README](../modules/collectors/power_benefit/README.md)、[service_catalog.py](../core/toolbox/service_catalog.py) | [update_power_benefit.py](../modules/collectors/power_benefit/update_power_benefit.py) |
| WPS 写入 | [操作和覆盖行为](windows-user-guide.md#11-wps-写入工具)、[defaults.json](../modules/upload/wps_writer/wps_excel_to_kdocs_config.defaults.json) | [test_wps_api_recovery.py](../core/tests/test_wps_api_recovery.py)、[test_wps_batch_reads.py](../core/tests/test_wps_batch_reads.py) |

## 本地运行目录与清理禁忌

安装版由 `desktop/gpui/src/paths.rs` 调用 Rust 服务的 `src/workspace.rs` 和 `src/workspace/layout.rs`。更新交接位于 `src/update_client/install.rs`，补丁还原位于 `src/windows_delta/stage.rs`，安装和回滚位于 `src/windows_update.rs`。这些服务模块均在 `native/price-xlsx/` 下。打包端仍由 `desktop/python/windows_delta.py` 生成补丁。

安装版用户目录 v3（及 v1/v2 事务迁移）详见 [docs/architecture.md](architecture.md#2-用户运行目录-v3-与兼容迁移)。源码开发期**切勿误删**以下未入库目录：

- `.toolbox/standalone-python/`：`.venv` 的基础解释器（见 `.venv/pyvenv.cfg`），删掉会直接破坏 `.venv`。
- `runtime/node/`：`scripts/setup_windows.ps1` 按 `.node-version` 准备的便携 Node（约 100 MB），上传功能依赖。
- 构建归档仅通过 `prune_build_archive.py` 回收；`dist/`、`desktop/gpui/target/`、`native/price-xlsx/target/` 为本地构建产物（默认临时载荷目录为 `dist/windows-payload/`）。

## 改动守则

1. 改页面或业务前，先查 `tool_metadata.py` → `commands.py` / `workflows.py`；服务表单由 `service_catalog.py` 导出，页面采集由 `page_contracts.py` 绑定。
2. 新增工具页须在 `tool_metadata.py` 注册 `tool_id` 并接通页面与服务；写入规则尽量复用 `tool_contracts.py`。
3. 改打包、更新或 Rust 后端先读 [docs/maintenance.md](maintenance.md) 与 [docs/architecture.md](architecture.md)，补丁变更须真机还原验证。
4. 按 [AGENTS.md](../AGENTS.md) 执行验证；用户可见变更记入 [CHANGELOG.md](../CHANGELOG.md) 的 `[Unreleased]`，内部重构不凑条目，不在仓库内新建历史审计/发布文档。
