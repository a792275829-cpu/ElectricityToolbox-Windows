# 仓库结构地图

给维护用的结构速查：每个目录/模块边界、载荷收录规则与改动守则。架构细节见 [architecture.md](architecture.md)，开发与发布流程见 [maintenance.md](maintenance.md)。

## 一句话结构

Windows 桌面应用：Rust/Tauri 外壳 + 原生 Tkinter 界面 + Python 业务脚本 + Rust Excel 原生后端。

```text
用户双击  →  desktop/src-tauri（Rust 宿主，NSIS 安装包内）
              ├─ 启动 Rust 任务服务  native/price-xlsx → 电力工具箱/bin/toolbox-service.exe
              └─ 启动 Tk 界面       电力工具箱/toolbox_launcher.pyw → 电力工具箱/toolbox/*
                                       └─ 各工具页调用对应业务目录脚本
```

## 顶层目录

| 目录 | 作用 | 变动约束 |
| --- | --- | --- |
| `desktop/` | Tauri 外壳（`src-tauri/`）、前端（`src/`）、桥接与更新器（`python/`）、桌面测试（`tests/`） | 调整须同步打包路径、CI 与更新器 |
| `native/price-xlsx/` | Rust Excel 后端，编译为 `toolbox-price-xlsx.exe` 与 `toolbox-service.exe` | 调整须同步消费者与打包规则 |
| `电力工具箱/` | Tk 界面框架（`toolbox/` 页面、命令、服务、任务、UI 组件）与业务回归（`tests/`） | 调整须同步页面 import 根 |
| `packaging/` | `windows/` 打包与依赖锁；`tauri/` 版本号与通用构建脚本 | 调整须同步构建与验收脚本 |
| `tools/` | 统一测试入口（`run_tests.py`）、文档链接校验（`check_doc_links.py`）与发布辅助脚本 | CI 与日常验证直接调用 |
| `00_启动/` | Windows 源码双击入口（`.cmd` 转调根目录 `*.ps1`） | 增删须同步文档 |
| `docs/` | 全部现行工程与用户文档，索引见 [docs/README.md](README.md) | 受 CI 白名单约束 |
| `.github/workflows/` | `windows-desktop.yml`（PR/主线校验）、`release.yml`（标签构建与发行） | 修改须同步 `docs/maintenance.md` |
| 业务工具目录（见下表） | 各工具入口脚本、配置样例、模板与模块测试 | 目录名由页面路径硬引用，勿随意改名 |

版本与工具链单一事实源：`.python-version`、`.node-version`、`rust-toolchain.toml`、`packaging/windows/requirements.txt`（根目录 `requirements.txt` 仅转引前者）。

## 根目录 `toolbox_*.py` 与载荷收录规则

根目录扁平存放共享模块 `toolbox_*.py`（无需手抄清单，直接列出根目录即可）。收录逻辑位于 `packaging/tauri/prepare_payload.py` 的 `runtime_source`：

- 根目录匹配 `toolbox_*.py` → 自动进载荷；**若命名不以 `toolbox_` 开头，源码能跑但安装版会缺文件**。
- 首层目录属于 `MODULE_DIRECTORIES`（15 个业务目录）→ 进载荷（跳过 `tests`/`docs`/`scripts-dev`、`test_*`、`.command` 及临时/锁文件）；**新增业务目录必须同步加入 `MODULE_DIRECTORIES`**。
- 正式构建要求干净工作区且只导出 `git ls-files -c`；显式开发构建含未跟踪文件，仅供本地验证。

## 工具页 ↔ 业务目录

工具注册见 `电力工具箱/toolbox/catalog.py`（按 `tool_id`），页面在 `pages.py` 与 `*_page.py`，通过 `commands.py` 调度业务脚本：

| 页面 `tool_id` | 业务目录 | 入口脚本 |
| --- | --- | --- |
| `online-energy` | `上网电量抓取/` | `export_online_energy.py` |
| `wind-forecast` | `风力预测截图/` | `wind_forecast_screenshot.py` |
| `market-table` | `市场表更新/` | `update_market_table.py` |
| `spot-price` | `现货价格更新/` | `update_spot_prices.py` |
| `transaction-info` | `交易系统信息更新/` | `update_transaction_info.py` |
| `power-benefit` | `功率调整收益统计表更新/` | `update_power_benefit.py` |
| `guangdong-price` | `广东电价预测/` | `train_d1_forecast.py`（D+1~D+15 递推，可仅用历史供需） |
| `trade-analysis` | `电力工具脚本/电力交易分析工具/` | `generate_electricity_report.py` |
| `section-analysis` | `500kV断面分析/` | 分析入口 + 浏览器拓扑编辑 |
| `daily-pdf-parser` | `广东运行日报PDF解析/` | `run_daily_pdf_parser.py` |
| `market-report` | `南方分公司电力市场日报/` | 日报生成 |
| `report` | `每日生产经营情况汇报自动生成工具/` | `scripts/` |
| `summary-upload` | `广东运行日报PDF解析/` + `电力工具脚本/电量汇总工具/` | 汇总表上传 |
| `group-upload` | `集团每日上传/` | `upload_daily_report.py` |
| `private-batch-upload` | `电力工具脚本/private-data-uploader-tool/` | `scripts/upload-private-data.mjs`（Node） |
| `wps-writer` | `wps自动/` | `wps_excel_to_kdocs_gui.py` |

上表各工具的正文由 `toolbox/app.py` 的工作区视口承载，固定操作和日志由 `toolbox/widgets.py` 的 `ToolPage` 管理。`wps-writer` 通过 `WpsWriterPage` 延迟嵌入 `WpsWriterFrame`。该框架管理自己的日志，并把工作台内的执行栏放在视口下方。

顶部工具条与右栏入口由 `toolbox/ui/toolbar.py` 和 `toolbox/app.py` 管理。任务筛选、结构化列表与选中详情由 `toolbox/ui/task_center.py` 管理。表单与界面尺寸分别复用 `toolbox/ui/form.py` 和 `toolbox/ui/tokens.py`，多文件清单与预览分别复用 `toolbox/ui/file_list.py` 和 `toolbox/ui/preview.py`。日期、路径行与写入确认从 `toolbox/page_support.py` 接入原有页面。

> `500kV断面分析/500kV节点拓扑.md` 属于 `prepare_payload.py` 的 `REQUIRED_RUNTIME_ASSETS` 运行时强依赖数据文件，不可移动或改写格式。

写入类高风险契约与针对性回归入口：

| 工具 | 契约与实现 | 回归测试 |
| --- | --- | --- |
| 市场表更新 | [日期与列映射](windows-user-guide.md#2-市场表更新)、[tool_contracts.py](../电力工具箱/toolbox/tool_contracts.py)、[update_market_table.py](../市场表更新/update_market_table.py) | [test_market_table_batch_write.py](../电力工具箱/tests/test_market_table_batch_write.py) |
| 功率调整收益 | [README](../功率调整收益统计表更新/README.md)、[power_benefit_page.py](../电力工具箱/toolbox/power_benefit_page.py)、[service_catalog.py](../电力工具箱/toolbox/service_catalog.py) | [test_power_benefit_update.py](../电力工具箱/tests/test_power_benefit_update.py) |
| WPS 写入 | [操作和覆盖行为](windows-user-guide.md#11-wps-写入工具)、[defaults.json](../wps自动/wps_excel_to_kdocs_config.defaults.json) | [test_wps_api_recovery.py](../电力工具箱/tests/test_wps_api_recovery.py)、[test_wps_batch_reads.py](../电力工具箱/tests/test_wps_batch_reads.py) |

## 本地运行目录与清理禁忌

安装版用户目录 v2 详见 [docs/architecture.md](architecture.md#2-用户运行目录-v2-与兼容迁移)。源码开发期**切勿误删**以下未入库目录：

- `.toolbox/standalone-python/`：`.venv` 的基础解释器（见 `.venv/pyvenv.cfg`），删掉会直接破坏 `.venv`。
- `runtime/node/`：`setup_windows.ps1` 按 `.node-version` 准备的便携 Node（约 100 MB），上传功能依赖。
- 构建归档仅通过 `prune_build_archive.py` 回收；`dist/`、`desktop/src-tauri/target/`、`native/price-xlsx/target/`、`desktop/src-tauri/payload/` 为本地构建产物。

## 改动守则

1. 改页面或业务前，先查 `catalog.py` → `commands.py` / `workflows.py`；服务表单由 `service_catalog.py` 导出，页面采集由 `page_contracts.py` 绑定。
2. 新增工具页须在 `catalog.py` 注册 `tool_id` 并接通页面与服务；写入规则尽量复用 `tool_contracts.py`。
3. 改打包、更新或 Rust 后端先读 [docs/maintenance.md](maintenance.md) 与 [docs/architecture.md](architecture.md)，补丁变更须真机还原验证。
4. 按 [AGENTS.md](../AGENTS.md) 执行验证；用户可见变更记入 [CHANGELOG.md](../CHANGELOG.md) 的 `[Unreleased]`，内部重构不凑条目，不在仓库内新建历史审计/发布文档。
