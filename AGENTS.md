# electricity-toolbox 工作约定

平台范围：仅维护 **Windows 10 / 11 x64**（Rust/GPUI 桌面界面 + Rust 任务服务/Excel 后端 + Python 业务脚本 + 少量 Node），不新增非 Windows 分支。

## 性能与语言选择

- **在保证业务正确性和数据安全的前提下，优先考虑性能，新增功能和重构尽可能使用 Rust 实现。** 批量数据处理、密集计算、文件解析和高频调用尤其优先使用 Rust。
- 优化现有功能时，先定位性能瓶颈，再评估是否将 Python 或 Node 中的耗时逻辑迁移到 Rust。使用相同输入对比优化前后的结果、耗时和内存占用。

## 按需查阅路由（文档与 Skill）

| 场景 | 按需加载入口 |
| --- | --- |
| 找文件、查工具映射、载荷收录 | [docs/project-structure.md](docs/project-structure.md) · [GPUI 工具接入 Skill](.agents/skills/gpui-tool-integration/SKILL.md) |
| 改三层协议、目录布局、后端开关、更新器 | [docs/architecture.md](docs/architecture.md) |
| 初始化、打包、归档回收、正式发行与止损 | [docs/maintenance.md](docs/maintenance.md) · [打包与发行 Skill](.agents/skills/release-and-packaging/SKILL.md) |
| Excel/WPS 写入、回读验收与引擎回退 | [Excel 与 WPS 安全 Skill](.agents/skills/excel-workbook-safety/SKILL.md) |
| GPUI 界面、PDF/HTML 模板与图表排版改动 | [视觉验收 Skill](.agents/skills/visual-verification/SKILL.md) |
| 16 个工具用户速查与文档总索引 | [docs/windows-user-guide.md](docs/windows-user-guide.md) · [docs/README.md](docs/README.md) |

## 核心安全与改动红线

- 动手前运行 `git status --short`，保留用户已有改动，只编辑当前任务所需文件；**修改、提交同步、正式发行三阶段严格分离**，普通修复不自动提交、推送、升版本或发版。
- 真实配置、凭据、Cookie、登录态、`.browser-profile/`、业务数据、缓存与构建产物一律 Git 忽略，绝不入库或写入日志/回复。
- 中文字段名、日期口径（`D`/`D-1`/`D-2`）、工作表名、单元格范围与文件名均为精确契约，不得猜测；默认不覆盖原始工作簿，Excel 写入退出码 `0` 不代表成功，必须重开回读关键单元格的值、顺序与显示格式。
- 各工具的 `auth_state.json`、锁文件与 `.browser-profile/` 必须各自独立，退出后不得遗留锁文件。

## 统一验证命令

禁止手拼 `PYTHONPATH` 或直接 `unittest discover`，统一走以下入口（长输出优先用 `--compact` / `-QuietBuild` 落盘到 `.toolbox/logs/`）：

```powershell
.venv\Scripts\python.exe tools\run_tests.py --compact                  # fast 档（日志落盘）
.venv\Scripts\python.exe tools\run_tests.py --module <name> --check-tags # 校验新测试显式声明 TOOLBOX_TEST_TAGS
.venv\Scripts\python.exe tools\run_tests.py --group desktop --compact  # 桌面/打包/文档/载荷护栏
.venv\Scripts\python.exe -X utf8 tools\check_doc_links.py              # 链接与 #anchor 校验
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\start_source_test.ps1 -Smoke -QuietBuild
```

被环境或外部服务阻塞时明确报告未验证部分，不冒充通过；不用生产数据跑自动上传测试。

## 文档卫生与长任务交接

- `CHANGELOG.md` 仅记录用户可见更新（CI 限最近 5 个已发布版本）；新增入库 Markdown 须在 [docs/README.md](docs/README.md) 直接链接并受 `test_maintenance_docs` 白名单校验，禁止创建历史评审/归档目录。
- **阶段交接（Handoff）**：长任务在调研、大重构或发版切阶段时，将交接摘要写入 `.toolbox/handoff/<主题>.md`（已 `.gitignore`），只记四项：当前目标、已确认决策、精确文件路径与下一步验证命令，供新会话接续，替代中途自动压缩。
