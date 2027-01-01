# 开发、打包与正式发行流程

长期红线见 [AGENTS.md](../AGENTS.md)，目录地图见 [project-structure.md](project-structure.md)，架构与后端开关见 [architecture.md](architecture.md)。开发、提交同步、上游对齐、正式发行彼此独立，不要求普通修复走完整发行链路。

## 1. 源码初始化与日常开发

工具链版本见 `.python-version`（Windows x64 CPython）、`.node-version`（私有上传工具）、`rust-toolchain.toml`（任务服务及 Excel 后端）、`desktop/gpui/rust-toolchain.toml`（GPUI）、`packaging/windows/requirements.txt` 和 `packaging/windows/runtime-win-x64.lock.txt`。

Windows CI 与发行任务复用 `.github/actions/windows-toolchain`。更新 `.python-version` 时同步更新 `install-python.ps1` 的 Windows x64 standalone 下载与 SHA-256。测试依赖装入独立虚拟环境，载荷从校验后的原始解释器目录构建。

```powershell
# 首次初始化（建 .venv、装依赖/Chromium、编译 Rust、准备便携 Node；仅调 Python 可加 -SkipNative）
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\setup_windows.ps1

# 正式源码启动 / GPUI 源码调试（测试数据在 .toolbox/gpui-test/data）
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\start_windows.ps1 -Source
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\start_source_test.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\start_source_test.ps1 -Smoke

# 单独重编 Rust 后端
.venv\Scripts\python.exe native/price-xlsx/build.py
```

也可双击 `scripts/setup_windows.cmd` 初始化，双击 `scripts/start_windows.cmd` 启动。修改 `requirements.txt` 或 `.python-version` 后，按 `runtime-win-x64.lock.txt` 头部命令重新生成锁文件，再运行严格测试。

双击 `scripts/start_source_test.cmd` 可启动 GPUI 调试版。控制台和自检快捷方式分别对应 `scripts/start_source_test_console.cmd`（`-Console`）和 `scripts/start_source_test_smoke.cmd`（`-Smoke`）。

### 统一测试与文档校验入口

不要手拼 `PYTHONPATH` 或直接 `unittest discover`。测试目录与分组只在 `tools/run_tests.py` 注册；新测试模块顶层必须显式声明 `TOOLBOX_TEST_TAGS = ()`、`("gui",)`、`("network",)` 或 `("gui", "network")`（Mock 网络不算联网）。

```powershell
.venv\Scripts\python.exe tools\run_tests.py                            # fast 档（非 GUI / 非联网 + desktop）
.venv\Scripts\python.exe tools\run_tests.py full --strict              # 全量严格档（发版前必跑）
.venv\Scripts\python.exe tools\run_tests.py --group desktop            # 桌面/更新/打包/文档护栏测试
.venv\Scripts\python.exe tools\run_tests.py --module test_date_inputs  # 指定模块，可重复
.venv\Scripts\python.exe -X utf8 tools\check_doc_links.py              # 全仓 Markdown 链接与 #anchor 校验
Push-Location desktop/gpui
cargo test --locked                                                    # GPUI Rust 测试
Pop-Location
```

日常改动遵循 [工作约定](../AGENTS.md)。修改文档后，除链接校验外还需运行 `.venv\Scripts\python.exe tools\run_tests.py --module test_maintenance_docs`，检查索引、白名单、篇幅和版本数量。

## 2. 上游对齐（按需执行）

上游 `a792275829-cpu/electricity-toolbox-scripts` 仅作功能参考，与 Windows 版本号解耦。逐项挑选功能与修复，不整合并入 macOS 实现；对齐结论写入提交信息或 PR 说明，不在仓库内新建历史评审文件。

## 3. Windows 打包、增量补丁与构建归档

### 打包模块分工
- `packaging/windows/build.ps1`：构建 GPUI 主程序与 NSIS 3.11 安装包，输出 `.sha256`、`source-X.Y.Z.json` 和 `updates-X.Y.Z/`。常规发行提供更新索引及直达补丁，重设基线时提供空补丁索引。
- `packaging/windows/prepare_payload.py` & `packaging/common/prepare_payload.py`：筛选运行源码、检查必需资源与 Playwright 版本一致、裁剪浏览器、生成默认配置。
- `packaging/common/build_support.py` / `prepare_workspace.py` / `workspace_layout.py` / `migrate_*.py`：源码导出、托管源码更新回滚、用户目录迁移。
- `packaging/common/version.py` & `packaging/common/release_notes.md`：同步 GPUI（`desktop/gpui/Cargo.toml`）和 Rust 后端（`native/price-xlsx/Cargo.toml`）的 Cargo 清单与锁文件；从 `CHANGELOG.md` 拼接通用安装说明生成发布正文。

### 构建与验收规则
- **干净源码约束**：正式构建要求干净 Git 工作区，仅导出已跟踪源码，**禁止携带本地业务总表**。未提交改动验证使用 `build.ps1 -DevelopmentBuild -PythonRoot <目录>`，产物入 `dist/windows-development/`，禁止发布；`-ForecastWorkbook` 仅可与 `-DevelopmentBuild` 联用。
- **本地构建与隔离验收**：
  ```powershell
  powershell -ExecutionPolicy Bypass -File packaging/windows/build.ps1 -PythonRoot 'C:/path/to/standalone-python' -Makensis 'C:/path/to/makensis.exe'
  .venv\Scripts\python.exe -X utf8 packaging/windows/accept_installer.py `
    --old 'C:/acceptance/old-setup.exe' --new 'C:/acceptance/new-setup.exe' `
    --gpui --patch 'C:/acceptance/old-to-new.patch.tar.xz'
  ```
  CI 通过 `TOOLBOX_MAKENSIS` 指定 NSIS 3.11。首个 GPUI 版本从 `v0.1.50` 完整覆盖升级并重设补丁基线，本地构建用 `-FullOnly`，验收用 `--gpui --full-only`。验收在隔离目录检查全新安装、覆盖升级、残留清理、数据保留和卸载，并运行已发布的旧版更新助手，验证安装完整包后自动启动新版并保留工作区数据。
  重设补丁基线时用 `-FullOnly`（验收改用 `--full-only`）。本地单独验补丁可用 `build_updates.py <验收目录> --base-root <旧验收目录> --no-fetch-history --output dist/windows`，禁止指向用户日常安装目录。
- **签名**：支持 `-SignCommandJson` / `TOOLBOX_SIGN_COMMAND_JSON`（含 `%1` 占位符）或 `-CertificateThumbprint` / `TOOLBOX_SIGN_CERT_THUMBPRINT`；未配置时来源记录标注 `unsigned`。
- **归档与回收**：`payload/app`、`payload/runtime/python` 重建前改名归档至 `dist/build-archive/<时间戳>/`，构建保留会话安全守卫（`-KeepGuard` 仅兼容旧参数）。预览用 `prepare_payload.py --dry-run` 或 `build.ps1 -DryRun -PythonRoot ...`；回收统一走 `prune_build_archive.py`（默认预览，显式 `--apply` 执行，拒绝归档目录外路径与链接/重解析点；成功构建可加 `-PruneArchive` 保留最近一份，失败现场保留至诊断结束）：
  ```powershell
  .venv\Scripts\python.exe packaging/windows/prune_build_archive.py --keep 1
  .venv\Scripts\python.exe packaging/windows/prune_build_archive.py --keep 1 --apply
  ```
- **环境防误删**：`.toolbox/standalone-python` 可能是 `.venv` 基础解释器，`runtime/node` 为便携 Node，清理前须核对；复制/移动源码后重建 `.venv`，不手改 `pyvenv.cfg`。
- **分享源码**建议导出所需 Git 提交。若需打包整个源码目录，先排除本地配置、缓存、日志和登录态，包括 `wps-auth-state.json`、`wps-browser-profile/` 以及其他模块独立的会话文件。

## 4. 正式发行 SOP（仅用户要求时执行）

Windows 版本单调递增，已公开的稳定版和暂停分发的版本都占用版本号。

- **PATCH** 修复错误、安全问题或性能回退，保持用户数据格式、已有配置、工作流与受支持的接口兼容。在同一发行系列内继续提供可验收的增量路径。
- **MINOR** 增加向后兼容的工具或能力，旧工作区和任务配置可继续使用。首次升级使用完整包重设增量补丁基线。
- **MAJOR** 用于需要用户迁移的破坏性变更，例如工作区结构、受支持接口或运行平台边界变化。发布正文说明兼容性、迁移步骤和回退方式，首次升级使用完整包重设增量补丁基线。

### 4.1 发行命令序列
1. 同步远端并回读：`git fetch origin main --tags`。整理 `CHANGELOG.md` 的 `[Unreleased]`。
2. 在短期分支执行版本同步与全量校验，提 PR 并等待 `windows` 检查。合并后等待该提交的 `main` push CI 通过，再从已回读的提交打附注标签：
   ```powershell
   .venv\Scripts\python.exe packaging/common/version.py set X.Y.Z --from-unreleased
   # 校验前手动裁剪 CHANGELOG.md，仅保留 [Unreleased] 和最近 5 个已发布版本
   .venv\Scripts\python.exe packaging/common/version.py check --tag vX.Y.Z --require-notes
   .venv\Scripts\python.exe tools/run_tests.py full --strict
   Push-Location desktop/gpui
   cargo test --locked
   Pop-Location
   git tag -a vX.Y.Z <通过CI的main提交> -m "Windows vX.Y.Z"
   git push origin refs/tags/vX.Y.Z
   git ls-remote origin refs/heads/main refs/tags/vX.Y.Z
   .venv\Scripts\python.exe tools/release_publish.py --tag vX.Y.Z --wait
   .venv\Scripts\python.exe tools/release_publish.py --tag vX.Y.Z --apply
   ```

### 4.2 CI 工作流与仓库设置
- **`windows-desktop.yml`**：PR、main push 与手动校验，运行全量回归、GPUI Rust 测试和隔离载荷冒烟。
- **`release.yml`** 由 `vX.Y.Z` 标签推送触发。正式手动重跑在同名标签 ref 上 dispatch，传入 `tag=vX.Y.Z` 和 `rehearsal=false`。主动重设基线时传 `full_only=true`。构建验收完成后，Actions 为包含提交、版本、正文哈希和完整附件摘要的清单生成构建证明，`publish-draft` 在 `release` 环境内创建或续传草稿。
- **发行演练** 在 GitHub Actions 的 Windows release 页面选源码分支，传入分支上高于最新稳定版的源码版本 `tag=vX.Y.Z`，保留 `rehearsal=true`。演练在 Runner 内完成全量测试、全新安装、覆盖升级及附件校验。有增量包时同时验证补丁还原。运行日志提供验收结果，二进制仅留在本次 Runner。
- **暂停分发演练** 在发行演练中填写 `simulate_paused`，指定源码版本之前最新的稳定标签。用更早的稳定版验收增量路径，并从模拟暂停版本验收完整包修复及数据保留。现有 Release 保持原状态。
- **`release_publish.py`** 默认 dry-run。凭据按 `GH_TOKEN` → `GITHUB_TOKEN` → `git credential fill` 读取。安装 GitHub CLI 以校验构建证明。脚本要求远端版本递增、附注标签与 `main` 的通过提交一致、正式发行流程通过、正文及附件与证明匹配。显式 `--apply` 复核后公开，并匿名回读所有下载链接。具备仓库 Release 写权限的维护者须通过此入口公开草稿。
- **仓库设置** `v*` 标签 Ruleset 禁止更新和删除，`release` 部署环境仅允许 `v*` 标签。主线通过 PR 变更，并要求 GitHub Actions 的 `windows` 检查。维护者可在 CI 通过后合并自己的 PR，批准人数为 0。

### 4.3 问题版本止损（暂停分发）
将公开版本转为 prerelease 并在正文顶部标注暂停说明。先验证备用稳定版本及其更新索引，执行后回读 latest 与可选增量路径的公开下载。历史附件继续服务补丁链，稳定渠道不会向已升级用户提供降级。修复版本用更高版本号，正式构建从可用的稳定基线验收补丁，并从已暂停版验收完整包覆盖升级，检查原有数据标记。

```powershell
.venv\Scripts\python.exe tools/release_yank.py --tag vX.Y.Z --dry-run
.venv\Scripts\python.exe tools/release_yank.py --tag vX.Y.Z --apply
```

GitHub 不可变发行锁定已公开附件与标签，允许更新正文、prerelease 和 latest 状态，与暂停分发方式兼容。启用前先在测试仓库验证公开、暂停与保留历史补丁的全过程。后续在发行环境接入 Windows 代码签名，使用现有签名参数，验收签名与时间戳后再要求签名产物。

## 5. 紧急通知维护（`notices` 分支）

仓库提供手动工作流 `.github/workflows/manage-notices.yml`（通过 GitHub Actions `workflow_dispatch` 触发），用于维护独立分支 `notices` 中的 `notices.json`，不污染 `main` 提交历史，也不触发 CI。

登录 GitHub 打开仓库 **Actions → 管理紧急通知 (Notices) → Run workflow**，直接复用仓库内置 `GITHUB_TOKEN` 执行 `tools/notices.py`：

- 支持 `add`（新增发布）、`replace_all`（覆盖为单条）、`disable` / `enable` / `remove`（按 ID 启停/删除）、`clear`（一键清空）、`list`（查看列表与 CDN 状态）、`init`（初始化 `notices` 分支）。
- 表单正文框为单行输入，可用 `\n` 表示换行；版本范围支持 `<=1.0.4`、`>=1.0.0`、`1.0.0..1.0.4` 或精确版本 `1.0.4`（留空为全部版本）。
- 每次执行完毕会在工作流 **Summary** 页展示当前通知表、模拟弹窗预览与 CDN 同步状态。
