# 架构、运行目录与后端参考

目标平台：**Windows 10 / 11 x64**。桌面界面为 Rust/GPUI（`desktop/gpui/`，旧 Tauri/React/Vite 壳子已下线，应用版本事实源为 `desktop/gpui/Cargo.toml` 与 `native/price-xlsx/Cargo.toml`），业务逻辑为 Python（第 16 个工具「私有数据批量上传」为 Node），Excel 与高频计算走 Rust 原生后端。

## 1. 三层架构与任务协议

```text
GPUI 桌面界面（desktop/gpui/，toolbox-gpui.exe）
        ↕ JSON-lines，协议版本 3
Rust 任务服务（toolbox-service.exe）
        ├─ desktop/python/service_compat.py → toolbox/service.py + desktop_ui.py
        ↕ 受管理工作进程（Job Object）
desktop/python/task_worker.py
        ↕
原业务脚本 / Python 模块 / 必需的 Node 工具与独立浏览器
```

- **界面层**：GPUI 原生窗口（`gpui-kit`）承载全部 16 个工具页面、表单、日志与更新交互；通过 RPC 读写配置和启动任务，不在界面线程执行业务闭包。
- **应用管理层**：负责单实例、托盘、窗口唤起、进程生命周期与 RPC 转发。
- **业务服务层**：Rust 管理协议 3、任务调度、SQLite 历史、请求去重、进程树、取消与日志。GPUI 通过 `--notify` 订阅合并的 `tasks-changed` 通知，再按游标拉取事件。内存保留 2,000 条事件，单条消息最多 16,000 个字符，历史日志从用户数据目录的 `logs/runs` 读取最后 2,000 行。
- **Python 适配层**按需处理桌面表单、预检与本地只读解析。PDF 与收益表日期识别共用独立的本地只读适配进程，每次重新读取文件。最多并行处理 4 个只读请求，共用 1 个空闲日期读取进程，通信故障时回收。
- **任务工作进程**由 Rust 按任务独立启动，通过标准输入接收参数。分析、报表、工作簿写入和外部提交均使用独立的进程树和现有任务名额。业务脚本使用随包 Python，私有批量上传继续由 Node 执行。
- **幂等与退出保护**：`start` 要求唯一请求标识，重复请求返回已有任务，不同参数复用标识报错；业务失败不自动重跑。Windows 子任务挂起创建后加入专用 Job Object，取消仅终止该任务进程树；不可安全中断的写入拒绝取消，界面退出时服务等待不可中断任务完成。
- **文件事务**：写入使用 Windows 内核互斥锁，配合文件指纹、临时文件、原子替换、外部修改检测与多文件回滚。

### 桌面任务历史与异常中断

GPUI 默认由 `desktop/gpui/src/rpc.rs` 启动 Rust 服务。源码启动脚本先构建当前配置的 `toolbox-service`，安装版使用工作区中的 `电力工具箱/bin/toolbox-service.exe`。需要排查兼容性时，在启动前设置 `TOOLBOX_SERVICE_BACKEND=python` 可切回 `desktop/python/service_bridge.py`。移除变量或设为 `rust` 即可恢复默认。运行中不会自动切换服务或重新提交请求。两种后端共用版本 1 的 SQLite 表和请求摘要格式。

- 用户数据目录下的 `.toolbox/task_history.sqlite3` 保存任务状态、时间、输出路径、可安全重试的参数和脱敏错误。首次建库时导入同目录的旧 `task_history.json`，保留原文件。
- 两种后端通过 `tasks.maintenance` 共用清理逻辑。桌面启动时检查一次，运行中每小时检查是否已执行当日自动清理。保留政策原子写入 `.toolbox/task-retention.json`。普通记录、成功日志、失败或取消日志分别默认保留 180、7、30 天。清理与任务写入用同一历史库事务串行，有任务在运行或排队时推迟清理。只删除已结束、无需核验的记录和由单一任务引用的 `logs/runs` 工作日志。目录重解析点、共享或被占用的日志跳过。待核验记录及日志长期保留。
- 任务诊断报告存入 `.toolbox/diagnostics`。报告包括后端类型、当前进行中和待核验的数量、过去 30 天仍保留的已结案任务结果和失败分类统计、保留策略及最近清理结果。
- `tasks` 返回实时任务和最多 50 条已结束记录。任务中心通过 `tasks.history` 分页读取已结束记录，按 `finished_at` 和 `rowid` 倒序，每页 25 条。可选 `filter` 为 `all`、`attention`、`pending`、`succeeded`、`cancelled` 或 `unsuccessful`。下页请求将上页的 `next` 作为 `before`，`next` 为空表示末页。查询不改变实时缓存，不返回重试参数。详情优先使用实时快照，旧记录的日志通过 `ui.logs.read` 按任务 ID 查找并检查日志目录。
- 工作进程启动前先保存任务。请求标识和参数摘要随任务一起写入，记录保留期间重发相同请求会得到原任务标识。新请求标识表示另一次操作。
- 服务启动时检查未结束任务所属的进程。Rust 新记录同时保存进程创建时间，以识别被复用的 PID。无法确认进程已退出时保留原记录。确认进程已退出后，明确标有 `not_started=true` 的排队记录转为已取消。其他中断任务标记为 `failed`，附加 `error_detail.code=interrupted` 和 `pending_verification=true`。结束时间表示发现中断的时间。用户应先核对文件或目标系统，服务不会自动重放任务。
- `cancel`、退出时确认取消、宿主断连时的普通任务取消共用同一个状态转换。协作任务在用户取消时收到检查点标记，宿主断连时允许其继续完成。外部提交拒绝取消，结果待核验时禁用重试。仅安全的失败或已取消任务允许手动重试，启动前再次校验参数及确认条件。
- 协议 3 继续返回原有 `error` 文本，另用 `error_detail` 提供错误分类、阶段及可用的退出码等信息。任务状态按创建、执行、可选的取消请求和结束顺序更新，终态不能重新转为运行中。

### 排队与安全检查点

- `start` 的可选字段 `priority` 支持 `low`、`normal`（默认）、`high`。它只影响调度，不改变请求摘要。排队期间用 `task.priority` 传入 `task_id` 与 `priority`。同级按进入队列的顺序，等待每满 120 秒提升一级，最高到加急。资源冲突时可先执行无关任务，最高级等待任务所需的冲突资源为其保留。
- 实时 `tasks` 沿用协议 3。排队项保持 `created`，`queue_position` 从 1 开始，`wait_reason` 只说明阻塞原因。运行项通过 `pausing`、`paused` 区分请求暂停和已确认暂停。排队时可取消，分配名额后恢复原有保护策略。宿主断连时撤销尚未分配名额的任务。队列和优先级仅在服务存活期间有效。
- 每个服务同时最多执行 3 个任务，其中分析、预测、汇总、PDF 和报告类合计最多 2 个，受保护的外部提交最多 1 个。同一工具仍拒绝重复启动。不同工具按已声明的工作簿、文件、目录包含关系、单元及上传登录环境互斥。现货价格与收益统计勾选的归湖、鮀莲、海风场站和批量上传的同名单元共用锁。WPS 可在执行时读取保存的配置，因此保守地与声明文件路径的任务串行。互斥范围为同一任务服务，另一个进程在同一历史库仍有未结束任务时拒绝新请求。
- 加急任务仅因名额不足而阻塞时，调度器可向较低优先级且支持检查点的可中断任务请求暂停。工作进程在主线程检查点确认后才让出名额，原进程和资源锁保留。暂停任务优先恢复，每个任务最多让出一次。取消仍走独立标记。外部提交及未确认暂停的任务始终占用名额。

### 私有数据批量上传与续传

GPUI 调用 `prepare_task` 时，Python 服务通过 Node 的 `--review-only` 在本地核对文件，返回合并确认信息和 `batch_review` 摘要。执行时在批量上传独立登录锁内复核摘要，提交前再次核对实际发送的字节。旧表单的 `verify` 参数不再影响回读。

Node 在用户数据目录 `.toolbox/batch-upload/` 按站点、单元和提交选项分开保存进度。文件以规范化路径摘要定位，以 SHA-256 核对内容。记录包含状态、时间、回读日期和匹配键摘要，不写入原文件、明文路径、响应正文或登录信息。原子替换发生在发送前和收到回执后。进度文件独立于任务历史，清理普通任务记录不会删除断点。

每次确认后在批量上传独立登录锁内清理该范围的过期记录，默认 365 天。保留本次选中的记录供回读，保留所有待核验或已收回执的未确认记录。已核验且过期的记录仅保留路径摘要和过期标记。以后选到该路径时会要求先在网站人工核对，再确认是否上传。

续传先合并回读历史提交，结束或中断时合并回读本次已提交部分。完整成功回执按日期、数据类型及适用的来源匹配唯一已上传记录。服务端未提供文件摘要，核验只能确认导入回执与平台状态一致。缺少可用日期时保留待核验，不猜测其他日期。明确全批失败允许下次确认重试，混合或不完整回执不能按返回顺序分配给文件。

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
