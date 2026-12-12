# 开发、打包与正式发行流程

长期红线见 [AGENTS.md](../AGENTS.md)，目录地图见 [project-structure.md](project-structure.md)，架构与后端开关见 [architecture.md](architecture.md)。开发、提交同步、上游对齐、正式发行彼此独立，不要求普通修复走完整发行链路。

## 1. 源码初始化与日常开发

工具链唯一事实源：`.python-version`（带 Tcl/Tk 的 Windows x64 CPython）、`.node-version`（私有上传工具与桌面前端）、`rust-toolchain.toml`（Rust MSVC）、`packaging/windows/requirements.txt`（依赖 pin，根 `requirements.txt` 仅转引它）与 `packaging/windows/runtime-win-x64.lock.txt`（含 SHA-256 锁文件）。

```powershell
# 首次初始化（建 .venv、装依赖/Chromium、编译 Rust、准备便携 Node；仅调 Python 可加 -SkipNative）
powershell -NoProfile -ExecutionPolicy Bypass -File .\setup_windows.ps1

# 正式源码启动 / 隔离源码调试（数据在 .toolbox/source-test/data，日志在 logs/source-test）
powershell -NoProfile -ExecutionPolicy Bypass -File .\start_windows.ps1 -Source
powershell -NoProfile -ExecutionPolicy Bypass -File .\start_source_test.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File .\start_source_test.ps1 -Smoke

# 单独重编 Rust 后端
.venv\Scripts\python.exe native/price-xlsx/build.py
```

也可双击 `00_启动/Windows初始化.cmd` 初始化，双击 `00_启动/Windows启动.cmd` 启动。修改 `requirements.txt` 或 `.python-version` 后，按 `runtime-win-x64.lock.txt` 头部命令重新生成锁文件，再运行严格测试。

### 统一测试与文档校验入口

不要手拼 `PYTHONPATH` 或直接 `unittest discover`。测试目录与分组只在 `tools/run_tests.py` 注册；新测试模块顶层必须显式声明 `TOOLBOX_TEST_TAGS = ()`、`("gui",)`、`("network",)` 或 `("gui", "network")`（Mock 网络不算联网）。

```powershell
.venv\Scripts\python.exe tools\run_tests.py                            # fast 档（非 GUI / 非联网 + desktop）
.venv\Scripts\python.exe tools\run_tests.py full --strict              # 全量严格档（发版前必跑）
.venv\Scripts\python.exe tools\run_tests.py --group desktop            # 桌面/更新/打包/文档护栏测试
.venv\Scripts\python.exe tools\run_tests.py --module test_date_inputs  # 指定模块，可重复
.venv\Scripts\python.exe -X utf8 tools\check_doc_links.py              # 全仓 Markdown 链接与 #anchor 校验
npm --prefix desktop test                                              # 桌面前端 Vitest
```

### 日常修改步骤
1. 先跑 `git status --short`，保留用户已有改动；查 `docs/project-structure.md` 确认调用方、GUI 入口与载荷收录规则。
2. 允许短期 `codex/*` 工作分支，`main` 为唯一长期集成主线。
3. 按风险运行最小充分验证；用户可见变化记入 `CHANGELOG.md` 的 `[Unreleased]`，内部整理不凑条目。
4. 仅在用户要求时提交/推送；只暂存本任务文件，推送后回读远端提交。

## 2. 上游对齐（按需执行）

上游 `a792275829-cpu/electricity-toolbox-scripts` 仅作功能参考，与 Windows 版本号解耦。逐项挑选功能与修复，不整合并入 macOS 实现；对齐结论写入提交信息或 PR 说明，不在仓库内新建历史评审文件。

## 3. Windows 打包、增量补丁与构建归档

### 打包模块分工
- `packaging/windows/build.ps1`：正式构建入口（输出 NSIS 安装包、`.sha256`、`source-X.Y.Z.json`、`updates-X.Y.Z/` 含 `windows-update-manifest.json` 与最近 3 版直达补丁）。
- `packaging/windows/prepare_payload.py` & `packaging/tauri/prepare_payload.py`：筛选运行源码、检查必需资源与 Playwright 版本一致、裁剪浏览器、生成默认配置。
- `packaging/tauri/build_support.py` / `prepare_workspace.py` / `workspace_layout.py` / `migrate_*.py`：源码导出、托管源码更新回滚、用户目录迁移。
- `packaging/tauri/version.py` & `packaging/tauri/release_notes.md`：同步 npm/Tauri/Rust 版本，从 `CHANGELOG.md` 拼接通用安装说明生成发布正文。

### 构建与验收规则
- **干净源码约束**：正式构建要求干净 Git 工作区，仅导出已跟踪源码，**禁止携带本地业务总表**。未提交改动验证使用 `build.ps1 -DevelopmentBuild -PythonRoot <目录>`，产物入 `dist/windows-development/`，禁止发布；`-ForecastWorkbook` 仅可与 `-DevelopmentBuild` 联用。
- **本地构建与隔离验收**：
  ```powershell
  powershell -ExecutionPolicy Bypass -File packaging/windows/build.ps1 -PythonRoot 'C:/path/to/standalone-python'
  .venv\Scripts\python.exe -X utf8 packaging/windows/accept_installer.py `
    --old 'C:/acceptance/old-setup.exe' --new 'C:/acceptance/new-setup.exe' `
    --patch 'C:/acceptance/old-to-new.patch.tar.xz'
  ```
  重设补丁基线时用 `-FullOnly`（验收改用 `--full-only`）。本地单独验补丁可用 `build_updates.py <验收目录> --base-root <旧验收目录> --no-fetch-history --output dist/windows`，禁止指向用户日常安装目录。
- **签名**：支持 `-SignCommandJson` / `TOOLBOX_SIGN_COMMAND_JSON`（含 `%1` 占位符）或 `-CertificateThumbprint` / `TOOLBOX_SIGN_CERT_THUMBPRINT`；未配置时来源记录标注 `unsigned`。
- **归档与回收**：`payload/app`、`payload/runtime/python`、`desktop/node_modules` 重建前改名归档至 `dist/build-archive/<时间戳>/`，构建保留会话安全守卫（`-KeepGuard` 仅兼容旧参数）。预览用 `prepare_payload.py --dry-run` 或 `build.ps1 -DryRun -PythonRoot ...`；回收统一走 `prune_build_archive.py`（默认预览，显式 `--apply` 执行，拒绝归档目录外路径与链接/重解析点；成功构建可加 `-PruneArchive` 保留最近一份，失败现场保留至诊断结束）：
  ```powershell
  .venv\Scripts\python.exe packaging/windows/prune_build_archive.py --keep 1
  .venv\Scripts\python.exe packaging/windows/prune_build_archive.py --keep 1 --apply
  ```
- **环境防误删**：`.toolbox/standalone-python` 可能是 `.venv` 基础解释器，`runtime/node` 为便携 Node，清理前须核对；复制/移动源码后重建 `.venv`，不手改 `pyvenv.cfg`。

## 4. 正式发行 SOP（仅用户要求时执行）

版本规则：Windows 版本单调递增，已发布版本不复用、不覆盖；跨 MAJOR/MINOR 自动重设增量补丁基线。

### 4.1 发行命令序列
1. 同步远端并回读：`git fetch origin main --tags`。整理 `CHANGELOG.md` 的 `[Unreleased]`（若已发布版本段落超过 8 个，滚动裁剪最旧段落，保留最近 5 个版本；更早历史与长篇发布稿由 Git 历史与 GitHub Releases 承载）。
2. 执行版本同步、全量校验、推送 `main`、等待 `windows-desktop.yml` 通过，再打标签并公开：
   ```powershell
   .venv\Scripts\python.exe packaging/tauri/version.py set X.Y.Z --from-unreleased
   .venv\Scripts\python.exe packaging/tauri/version.py check --tag vX.Y.Z --require-notes
   .venv\Scripts\python.exe tools/run_tests.py full --strict
   npm --prefix desktop test
   git tag vX.Y.Z
   git push origin refs/tags/vX.Y.Z
   git ls-remote origin refs/heads/main refs/tags/vX.Y.Z
   .venv\Scripts\python.exe tools/release_publish.py --tag vX.Y.Z --wait --apply
   ```

### 4.2 CI 工作流与仓库设置
- **`windows-desktop.yml`**：PR、main push 与手动校验，跑全量检查与载荷冒烟。
- **`release.yml`**：推送 `vX.Y.Z` 标签触发（手动重跑须在同名标签 ref 上 dispatch 且 `-f tag=vX.Y.Z`；主动重设基线传 `full_only`）。`build-and-verify` 跑全量测试、校验上一稳定版、构建 NSIS 与补丁、隔离安装/升级/补丁还原验收并生成 GitHub Artifact Attestations；`publish-draft` 在 `release` Environment 创建/续传草稿。
- **`release_publish.py`**：默认 `--dry-run`，凭据按 `GH_TOKEN` → `GITHUB_TOKEN` → `git credential fill` 读取（禁写命令行/日志）。校验标签、workflow 结论、草稿附件与哈希后，显式 `--apply` 公开并匿名 GET 验所有公开链接返回 HTTP 200。
- **仓库设置**：`v*` 标签 Ruleset 限制删除与强推；`main` 必过 `windows-desktop.yml` 的 `windows` 检查；`release` Environment 允许 `v*` 部署且自动模式不启用 Required reviewers。

### 4.3 问题版本止损（暂停分发）
将公开版本转为 prerelease 并在正文顶部标注暂停说明，保留历史附件供补丁链使用；修复后递增版本号重新发行：

```powershell
.venv\Scripts\python.exe tools/release_yank.py --tag vX.Y.Z --dry-run
.venv\Scripts\python.exe tools/release_yank.py --tag vX.Y.Z --apply
```
