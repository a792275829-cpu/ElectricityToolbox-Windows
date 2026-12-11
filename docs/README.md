# 文档索引

本仓库采用**单一事实源（SSOT）+ 无过程垃圾**结构，由 `desktop/tests/python/test_maintenance_docs.py` 自动守护。工作树只保留当前有效的规范与契约文档；历史发行稿、审计与验证记录统一由 Git 历史与 GitHub Releases 承载。

## 现行文档

| 文档 | 受众与用途 | 什么时候看 |
| --- | --- | --- |
| [`../README.md`](../README.md) | 项目首页（下载入口、16 工具一览） | 了解项目与快速跳转 |
| [`../AGENTS.md`](../AGENTS.md) | AI 与开发硬红线、文档卫生规范（≤ 6 KB） | **改代码与文档前必读** |
| [`windows-user-guide.md`](windows-user-guide.md) | 终端用户手册（安装、配置、16 工具操作与排障） | 首次使用或查具体操作 |
| [`project-structure.md`](project-structure.md) | 仓库目录地图、工具页映射、载荷规则与改动守则 | 找文件、判断改动影响面 |
| [`architecture.md`](architecture.md) | 三层架构、用户目录 v2、Rust 后端边界与环境变量速查、自动更新 | 改 IPC、后端开关、目录迁移或更新器 |
| [`maintenance.md`](maintenance.md) | 源码初始化、统一测试、打包/补丁、归档回收、CI 与正式发行 SOP | 开发调试、打包验收或发版 |
| [`../CHANGELOG.md`](../CHANGELOG.md) | 逐版本用户可见更新（滚动保留最近 5 版，CI 限 ≤ 8 版） | 查近期版本变化或准备发版 |

## 业务契约与运行时文档

- **业务技术契约 / API**：[广东电价预测接口](../广东电价预测/gdfire_api.md)、[500kV 断面分析](../500kV断面分析/README.md)、[功率调整收益统计表](../功率调整收益统计表更新/README.md)、[广东运行日报 PDF 解析](../广东运行日报PDF解析/README.md)、[现货价格更新](../现货价格更新/README.md)、[私有数据批量上传](../电力工具脚本/private-data-uploader-tool/README.md)。
- **脚本 / 运行时强依赖（不可删除或改写格式）**：
  - [`../500kV断面分析/500kV节点拓扑.md`](../500kV断面分析/500kV节点拓扑.md)（`prepare_payload.py` 的 `REQUIRED_RUNTIME_ASSETS`）
  - [`../packaging/tauri/release_notes.md`](../packaging/tauri/release_notes.md)（`version.py --release-notes` 拼接的通用安装说明）
