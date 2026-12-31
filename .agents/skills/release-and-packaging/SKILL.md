---
name: release-and-packaging
description: Execute Windows packaging, isolated installer/patch acceptance, version tagging, GitHub release publishing, or release yanking. Only load when the user explicitly requests packaging or releasing.
---

# 打包、验收与正式发行 SOP

详细背景、CI 工作流与参数边界以 [docs/maintenance.md](../../../docs/maintenance.md) 为单一事实源；普通修复**禁止**自动升版本、打标签或发版。

## 1. 本地开发构建与隔离验收

- 未提交改动仅可用 `-DevelopmentBuild`（产物入 `dist/windows-development/`，禁止发布）；正式构建要求干净工作区且禁止携带本地业务总表。
- 本地构建与验收：
  ```powershell
  powershell -ExecutionPolicy Bypass -File packaging/windows/build.ps1 -PythonRoot '<standalone-python>' -Makensis '<makensis.exe>'
  .venv\Scripts\python.exe -X utf8 packaging/windows/accept_installer.py --old '<old-setup.exe>' --new '<new-setup.exe>' --gpui --patch '<patch.tar.xz>'
  ```
- 重设补丁基线（MINOR / MAJOR 首次升级或跨代切换）时构建加 `-FullOnly`，验收加 `--full-only`。
- 回收旧归档统一走 `packaging/windows/prune_build_archive.py --keep 1`（先预览再 `--apply`）；严禁误删 `.toolbox/standalone-python` 与 `runtime/node`。

## 2. 正式发行检查点（仅用户明确要求时）

1. `git fetch origin main --tags`，整理 [CHANGELOG.md](../../../CHANGELOG.md) 的 `[Unreleased]`（保持最多 5 个已发布版本）。
2. 版本同步与严格验证：
   ```powershell
   .venv\Scripts\python.exe packaging/common/version.py set X.Y.Z --from-unreleased
   .venv\Scripts\python.exe packaging/common/version.py check --tag vX.Y.Z --require-notes
   .venv\Scripts\python.exe tools/run_tests.py full --strict --compact
   Push-Location desktop/gpui; cargo test --locked; Pop-Location
   ```
3. 合并 PR 并确认 `main` 的 `windows-desktop.yml` 通过后，从已回读提交打附注标签 `git tag -a vX.Y.Z <commit> -m "Windows vX.Y.Z"` 并推送。
4. 公开草稿先 dry-run 再 `--apply`：`tools/release_publish.py --tag vX.Y.Z --wait` → `--apply`。
5. 问题版本止损走 `tools/release_yank.py --tag vX.Y.Z --dry-run` → `--apply`。
