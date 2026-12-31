# 文档索引

新增 Markdown 须在本页直接链接。评审、验收记录留在提交或 PR 中，旧版说明见 Git 历史与 GitHub Releases。

## 使用与维护

| 任务 | 查阅 |
| --- | --- |
| 下载、安装、查看近期变化 | [项目首页](../README.md) · [用户速查](windows-user-guide.md) · [更新日志](../CHANGELOG.md) |
| 定位工具页面、业务代码与打包资源 | [仓库结构](project-structure.md) |
| 修改跨层协议、用户目录、后端或更新器 | [架构参考](architecture.md) |
| 开发、验证、打包与发行 | [工作约定](../AGENTS.md) · [维护流程](maintenance.md) |

## 业务契约

- 分析与预测见[功率调整助手](../modules/analysis/power_adjust/README.md)、[500kV 断面分析](../modules/analysis/section_analysis/README.md)和[广东电价预测](../modules/analysis/guangdong_price/gdfire_api.md)。
- 工作簿更新见[功率调整收益统计表](../modules/collectors/power_benefit/README.md)和[现货价格更新](../modules/collectors/spot_price/README.md)。
- 解析与上传见[广东运行日报 PDF 解析](../modules/reports/daily_pdf_parser/README.md)、[私有数据批量上传](../modules/upload/private_batch_upload/README.md)和[集团每日上传模板](../modules/upload/group_upload/templates/README.md)。

## 资源与发行

- [项目来源](../NOTICE.md) · [应用图标](../desktop/assets/README.md) · [截图字体](../modules/collectors/wind_forecast/fonts/README.md)
- [500kV 节点拓扑](../modules/analysis/section_analysis/node_topology.md)由打包脚本收录为运行时资源。[通用安装说明](../packaging/common/release_notes.md)由发行脚本拼接。两份文件均须保留原格式。

## 按需 Agent Skills

- [视觉验收](../.agents/skills/visual-verification/SKILL.md)：GPUI 页面、PDF 报表与 HTML 报告渲染看图自检。
- [打包与发行](../.agents/skills/release-and-packaging/SKILL.md)：Windows 构建、隔离验收、打标签发布与暂停分发止损。
- [Excel 与 WPS 安全](../.agents/skills/excel-workbook-safety/SKILL.md)：工作簿副本验证、写后回读、Rust/openpyxl 回退与独立登录态。
- [GPUI 工具接入](../.agents/skills/gpui-tool-integration/SKILL.md)：工具页注册、表单契约、载荷收录与文档同步全链路。
