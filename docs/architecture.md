# 架构、运行目录与后端参考

目标平台：**Windows 10 / 11 x64**。桌面界面为 Rust/GPUI（`desktop/gpui/`，旧 Tauri/React/Vite 壳子已下线，应用版本事实源为 `desktop/gpui/Cargo.toml` 与 `native/price-xlsx/Cargo.toml`），业务逻辑为 Python（第 16 个工具「私有数据批量上传」为 Node），Excel 与高频计算走 Rust 原生后端。

## 1. 三层架构与任务协议

```text
GPUI 桌面界面（desktop/gpui/，toolbox-gpui.exe）
        ↕ JSON-lines，协议版本 3
Rust 任务服务（toolbox-service.exe）
        ↕ 受管理工作进程（Job Object）
desktop/python/service_bridge.py → 电力工具箱/toolbox/service.py + desktop_ui.py
        ↕
原业务脚本 / Python 模块 / 必需的 Node 工具与独立浏览器
```

- **界面层**：GPUI 原生窗口（`gpui-kit`）承载全部 16 个工具页面、表单、日志与更新交互；通过 RPC 读写配置和启动任务，不在界面线程执行业务闭包。
- **应用管理层**：负责单实例、托盘、窗口唤起、进程生命周期与 RPC 转发。
- **业务服务层**：白名单工具/操作、参数校验、请求去重、并发控制、取消、日志与事件队列（各保留最多 2,000 项，单条日志限长并走脱敏规则）。
- **幂等与退出保护**：`start` 要求唯一请求标识，重复请求返回已有任务，不同参数复用标识报错；业务失败不自动重跑。Windows 子任务挂起创建后加入专用 Job Object，取消仅终止该任务进程树；不可安全中断的写入拒绝取消，界面退出时服务等待不可中断任务完成。
- **文件事务**：写入使用 Windows 内核互斥锁，配合文件指纹、临时文件、原子替换、外部修改检测与多文件回滚。

## 2. 用户运行目录 v2 与兼容迁移

- **安装版载荷**：`%LOCALAPPDATA%\电力工具箱\payload`（含 `app/`、`runtime/`、`defaults/`、`bootstrap/`、`manifest.json`）。
- **安装版用户工作区**：`%APPDATA%\com.electricity.toolbox`
  - `app/`：受发行清单管理的业务源码（更新可替换；检测到本地修改时先完整备份到 `backups/source-updates/` 再恢复发行源码）
  - `data/`：用户拥有的配置、独立登录态、浏览器 profile、数据总表与输出（更新保留）
  - `samples/`、`state/`、`backups/`、`logs/`、`cache/`
- **源码调试隔离**：`start_source_test.ps1` 与 `start_gpui_test.ps1` 均构建并启动 GPUI，测试数据位于 `.toolbox/gpui-test/data/`，独立于安装版数据目录。
- **路径解析**：源码和模板从 `app/` 读取，内部写入统一走 `toolbox_storage.data_path()`（Node 侧走 `storage-paths.mjs`），仅在设置 `TOOLBOX_CODE_ROOT` / `TOOLBOX_DATA_ROOT` 时生效；外部工作簿路径保持原值。
- **迁移工具**：
  - 手动迁移工作区：`.venv\Scripts\python.exe packaging\tauri\workspace_layout.py <用户目录>`（导入旧开发数据加 `--import-from <旧目录>`，执行前须关闭工具箱与浏览器任务）。
  - 迁入测试样例：`migrate_samples.py --source <原目录> --destination <用户目录> --app-home`。
  - 迁入预测总表：`migrate_forecast_data.py --source <原目录> --destination <用户目录>`。

## 3. Rust 后端边界与回退口径

`native/price-xlsx/` 编译产出 `toolbox-price-xlsx.exe`（Excel/计算后端）与 `toolbox-service.exe`（任务服务）。构建命令：`.venv\Scripts\python.exe native/price-xlsx/build.py`。

| 模块 | Rust 承担范围 | Python 保留范围与回退边界 |
| --- | --- | --- |
| 500kV 断面 | 节点/别名匹配、跨表去重、拓扑、Decimal 均值、区间汇总与分类 | 工作簿入口、图表与报告渲染 |
| 交易分析与电量汇总 | 新旧表解析、报价分段、聚合、偏差排名、批量读取与 `sheetData` 写出 | HTML、openpyxl 样式/合并/列宽与 Tk |
| 电价预测 | `read_frame`/`write_frame` 精简传输、日期与特征预处理、滞后/滚动与评价 | 数据源读取、节假日、sklearn 训练与输出 |
| PDF 图表 | 网格、坐标轴、颜色解混、中位覆盖率、分类容量与校准 | PDFium/pdfplumber、系统 OCR、Pillow 与文档输出 |
| 市场接口与补录 | JSON/表格整理、指标聚合、`market_manual` 36 格校验、`wps_url_choices` | HTTP、重试、浏览器与独立登录态 |
| Excel 检查与更新 | XML 扫描、共享公式、稀疏单元格、定点写入、追加行与包保留检查 | 复杂合并样式、数组/数据表公式、ISO 日期交还 openpyxl |
| 文件事务与任务服务 | 指纹、互斥锁、备份替换、协议 3 调度、Job Object 取消与受保护写入 | 原业务工作进程与回读验证 |

- **数值与回退口径**：中文字段、日期偏移、工作表顺序与 Decimal 口径沿用原实现；预测浮点归约允许 `rtol=atol=1e-10`（NaN 位置、列顺序与 dtype 严格一致）。`auto` 模式仅在纯读取/计算不支持时回退 Python；**已进入原生写入后不自动切换引擎重试**。
- **局部检查**：收益统计默认通过 `toolbox_workbook_inspection.py` 流式读取关键列，遇复杂合并/边框传播自动回退完整工作簿。交易系统信息尾部检查在 `auto` 模式下默认走 Python（`native_in_auto=False`）。

### 环境变量速查表

| 变量 | 可选值（默认） | 作用 |
| --- | --- | --- |
| `TOOLBOX_XLSX_BACKEND` | `auto` / `rust` / `python`（`auto`） | 控制 Excel 读写及流式总表后端 |
| `TOOLBOX_DOMAIN_BACKEND` | `auto` / `rust` / `python`（继承 `XLSX`） | 控制业务计算内核；`rust` 严格报错不回退 |
| `TOOLBOX_500KV_BACKEND` | `auto` / `rust` / `python`（`auto`） | 500kV 断面模块独立后端开关 |
| `TOOLBOX_COMPUTE_BACKEND` | `auto` / `rust` / `python`（`auto`） | 控制 PDF 图表计算后端 |
| `TOOLBOX_FEATURE_BACKEND` | `auto` / `python`（`auto`） | 控制电价预测特征工程实现 |
| `TOOLBOX_BENEFIT_INSPECT_BACKEND` | `auto` / `full` / `stream`（`auto`） | 功率调整收益表写入前检查模式 |
| `TOOLBOX_BENEFIT_VERIFY_BACKEND` | `auto` / `full` / `stream`（`auto`） | 功率调整收益表写后回读校验模式 |
| `TOOLBOX_FRAME_TRANSPORT` | `file` / `pipe`（`file`） | `read_frame` JSON 传输方式 |
| `TOOLBOX_FORECAST_MERGE` | `incremental` / `full`（`incremental`） | 预测总表合并策略 |
| `TOOLBOX_EXCEL_SESSION` | `auto` / `oneshot` / `session`（`auto`） | 交易报告批次原生进程与只读缓存策略（上限 4 项 / 16 MiB） |
| `TOOLBOX_REPORT_PDF_E2E` | `1`（关闭） | 启用真实 PDF 集成回归 |

性能对照脚本位于 `native/price-xlsx/`（`benchmark_consumers.py`、`benchmark_updates.py`、`benchmark_hotspots.py`、`benchmark_remaining.py`）与 `packaging/windows/benchmark_excel.py`，所有对照输出写至临时目录，不改写真实工作簿。

## 4. 使用边界与自动更新机制

- **自动更新**：安装版通过 `WindowsUpdater` 检查本仓库 Windows 正式版。优先选择总大小最小的文件增量补丁（`windows-update-manifest.json` + `.patch.tar.xz`），通过同级临时目录和 NTFS 硬链接还原并全量校验。补丁缺失、校验失败或旧目录被修改时回退完整 NSIS 安装包。切换失败自动恢复旧程序，配置与数据保留。运行任务期间禁止更新。
- **更新交接协议**：Tauri/Tk 使用 schema 1 和 2，助手等待宿主、界面和后台三个进程退出。GPUI 完整包使用 schema 3，增量包使用 schema 4，助手逐个核对 `host` 和 `service` 的进程标识及映像路径。业务后台可以是工作区内的 Rust 服务，也可以是由安装载荷内的 Python 解释器运行的 `service_bridge.py`。GPUI 启动的 Python 下载进程在宿主退出前回收，任务服务在最终交接前原子锁定任务入口。旧版完整包更新助手要求载荷内的 `desktop/python/native_bridge.py` 非空，GPUI 继续随包携带这个兼容文件，应用启动由原生主程序负责。
- **更新事务**：更新助手在程序目录外的 `state/windows-update-recovery/` 持久化恢复状态及安装、卸载注册表快照，登记当前用户登录时的恢复入口后才移动旧版。完整安装进程归属更新助手的 Job Object。新版必须完成后台协议检查、显示主窗口并持续运行 5 秒，之后才能提交并删除旧版备份。事务中断后重新登录 Windows 会回滚未提交的程序目录与注册表，或补做已提交的清理。恢复不移动用户 `data/`，重做恢复允许重复执行。该机制由使用新版更新助手的应用内更新提供。
- **跨代升级边界**：0.1.27 及更早版本需完整升级一次后才能走增量补丁；0.1.24 及更早旧仓库版本需手动安装一次新仓库完整安装包。
- **运行依赖边界**：正式安装包自带 Python、Tcl/Tk、Node、Chromium 与业务依赖，按当前用户安装（暂未配置代码签名；缺失 WebView2 时安装程序在线下载）。图片标签识别依赖 Windows 简体中文系统 OCR；WPS 自动化优先使用本机 Chrome/Edge 并使用独立 profile 与端口。
