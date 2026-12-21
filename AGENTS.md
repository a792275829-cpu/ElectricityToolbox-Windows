# electricity-toolbox 工作约定

平台范围：仅维护 **Windows 10 / 11 x64**（混合运行时：Rust/GPUI 原生桌面界面 + Rust 任务服务/Excel 后端 + Python 业务脚本 + 少量 Node）。不新增非 Windows 分支；原有 Tk 页面及桥接代码已移除。

## 按需查阅路由（单一事实源）

| 任务场景 | 必读文档 |
| --- | --- |
| 找文件、查调用链、判断载荷收录 | [docs/project-structure.md](docs/project-structure.md) |
| 改桌面三层协议、工作区目录、Rust 后端/开关、自动更新 | [docs/architecture.md](docs/architecture.md) |
| 初始化、测试、打包、归档回收、上游对齐、正式发行 | [docs/maintenance.md](docs/maintenance.md) |
| 查 16 个工具的终端用户操作与配置 | [docs/windows-user-guide.md](docs/windows-user-guide.md) |
| 全部文档与归档边界 | [docs/README.md](docs/README.md) |

## 默认执行与改动边界

- 修改、安装、配置、修复类请求默认直接实施；仅在业务口径、覆盖范围或破坏性操作有实质歧义时询问。最终汇报简明列出：完成内容、验证结果、输出路径与遗留问题。
- 动手前运行 `git status --short`，保留用户已有改动，不顺带格式化或清理无关文件；只编辑当前任务所需文件。
- 优先复用现有解析、计算、登录、写入与 GUI 适配逻辑；修改功能时同步核对调用方、测试、GUI 入口与载荷收录规则（`toolbox_*.py` 与 `MODULE_DIRECTORIES`）。
- 源码主线是 `main`（允许短期 `codex/*` 分支）。**修改、提交同步、正式发行三阶段严格分离**：普通修复不自动提交、推送、升级版本或发版；仅在用户明确要求时暂存本任务文件并同步，推送后回读远端提交。
- 真实配置、凭据、Cookie、登录态、`.browser-profile/`、业务数据、缓存与构建产物一律 Git 忽略，绝不入库或写入日志/回复。

## 数据、Excel 与浏览器安全红线

- 用户给出的中文字段名、日期口径（`D`/`D-1`/`D-2`）、工作表名、单元格范围、字段顺序与输出文件名均为精确契约，不得猜测或擅自改写；优先按标签/日期/表头定位。
- 默认不覆盖用户原始工作簿，真实验证用副本或指定输出。Excel 写入退出码 `0` 不代表成功，必须重开文件回读关键单元格的值、顺序与显示格式（百分比、日期、空值、覆盖行为）。用户明确要求「执行真实写入」时须完成真实写入与回读。
- `上网电量抓取`、`市场表更新`、`集团每日上传` 等工具的 `auth_state.json`、锁文件与 `.browser-profile/` 必须各自独立，禁止合并复用；退出后不得遗留锁文件。

## 验证策略与工具链事实源

- 版本事实源：Python 见 `.python-version`（`.venv\Scripts\python.exe`），依赖见 `packaging/windows/requirements.txt`（锁文件 `runtime-win-x64.lock.txt`），Node 见 `.node-version`，Rust 见 `rust-toolchain.toml`（GPUI 见 `desktop/gpui/rust-toolchain.toml`），应用版本见 `desktop/gpui/Cargo.toml`（与 `native/price-xlsx/Cargo.toml` 同步）。
- 采用最小充分验证，**统一走测试入口**（禁止手拼 `PYTHONPATH` 或直接 `unittest discover`）：
  ```powershell
  .venv\Scripts\python.exe tools\run_tests.py                          # fast 档
  .venv\Scripts\python.exe tools\run_tests.py --module <name>          # 针对性模块
  .venv\Scripts\python.exe tools\run_tests.py --group desktop          # 桌面/打包/文档护栏
  .venv\Scripts\python.exe -X utf8 tools\check_doc_links.py            # 链接与 #anchor 校验
  powershell -NoProfile -ExecutionPolicy Bypass -File .\start_source_test.ps1 -Smoke
  ```
- 新测试模块顶层必须显式声明 `TOOLBOX_TEST_TAGS = ()` 或 `("gui", "network")`。被环境/外部服务阻塞时明确报告未验证部分，不冒充通过；不用生产数据跑自动上传测试。

## 文档与版本卫生（CI 强约束）

- `CHANGELOG.md` 是逐版本用户可见更新的唯一来源（先记 `[Unreleased]`，内部整理不凑条目，CI 限最近 5 个已发布版本，更早历史见 Git / Releases）；发版、打包与验收细则严格按 [docs/maintenance.md](docs/maintenance.md) 执行。
- 文档分工与防漂移：`docs/windows-user-guide.md` 仅作终端用户轻量速查（CI 限 ≤ 16 KB，不逐按钮复述 UI）；复杂业务字段口径/CLI 就近放各自业务目录 `README.md`（简单工具不建）；跨模块“不能这样改”的负向约束写进 `docs/architecture.md`，模块级踩坑绑定到回归测试 docstring 与对应业务 `README.md`（不另建 `decisions.md`）。
- 新增 Markdown 必须在 [文档索引](docs/README.md) 直接链接。现行工程文档集中在 `docs/`（受白名单校验），禁止在根目录、`desktop/`、`packaging/`、`native/` 新增未登记文档，禁止创建 `docs/releases/`、`docs/reviews/` 等历史过程归档目录；新增/改动工具页须同步 `docs/project-structure.md` 映射表（CI 自动校验 `catalog.py` 一致性）。
- 纯文档改动或标题变更后，必须运行 `check_doc_links.py` 与 `run_tests.py --module test_maintenance_docs`。
