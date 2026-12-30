<div align="center">
  <img src="desktop/assets/app-icon-256.png" width="108" height="108" alt="电力工作工具箱应用图标">
  <h1>电力工作工具箱 · Windows 版</h1>
  <p>面向 Windows 10 / 11 的电力业务桌面工具箱：电量采集、市场表更新、电价与断面分析、日报生成及批量上传。</p>

  <p>
    <a href="https://github.com/a792275829-cpu/ElectricityToolbox-Windows/releases/latest">
      <img src="https://img.shields.io/github/v/release/a792275829-cpu/ElectricityToolbox-Windows?label=%E6%9C%80%E6%96%B0%E7%89%88%E6%9C%AC&color=1D567E&labelColor=485868&style=flat-square" alt="最新版本">
    </a>
    <img src="https://img.shields.io/badge/%E8%BF%90%E8%A1%8C%E5%B9%B3%E5%8F%B0-Windows%2010%2F11%20x64-1D567E?labelColor=485868&style=flat-square" alt="运行平台 Windows 10/11 x64">
    <a href="https://github.com/a792275829-cpu/ElectricityToolbox-Windows/actions/workflows/windows-desktop.yml">
      <img src="https://img.shields.io/github/actions/workflow/status/a792275829-cpu/ElectricityToolbox-Windows/windows-desktop.yml?branch=main&label=%E6%9E%84%E5%BB%BA%E7%8A%B6%E6%80%81&labelColor=485868&style=flat-square" alt="构建状态">
    </a>
  </p>

  <p>
    <a href="https://github.com/a792275829-cpu/ElectricityToolbox-Windows/releases/latest">
      <img src="https://img.shields.io/badge/%E2%AC%87%EF%B8%8F%20%E4%B8%8B%E8%BD%BD%20Windows%20x64%20%E5%AE%89%E8%A3%85%E5%8C%85-1D567E?style=for-the-badge" alt="下载 Windows x64 安装包">
    </a>
  </p>

  <p>
    <a href="#安装与更新">安装与更新</a> ·
    <a href="#工具一览">工具一览</a> ·
    <a href="#常见问题">常见问题</a> ·
    <a href="docs/windows-user-guide.md">使用指南</a> ·
    <a href="CHANGELOG.md">更新日志</a> ·
    <a href="https://github.com/a792275829-cpu/ElectricityToolbox-Windows/issues/new/choose">问题反馈</a>
  </p>
</div>

---

## 安装与更新

1. 打开[最新发行页](https://github.com/a792275829-cpu/ElectricityToolbox-Windows/releases/latest)，在 **Assets** 中下载以 `_windows_x64_setup.exe` 结尾的完整安装包。
2. 若本机正在运行旧版工具箱，先完全退出，再运行安装包；完成后从开始菜单打开 **「电力工具箱」**。
3. 首次使用在线取数、上传或 WPS 写入功能时，在界面右侧配置对应的业务账号与权限，详见[首次登录和本地配置](docs/windows-user-guide.md#首次登录和本地配置)。

> [!TIP]
> **开箱即用 & 自动更新**：安装包已内置 Python、Node、Chromium 与 Tcl/Tk 运行环境，无需额外配置。后续可在应用内一键检查更新并增量升级，安装过程自动保留本地配置和业务数据。跨代升级与边界说明见[使用边界与自动更新](docs/architecture.md#4-使用边界与自动更新机制)。

## 工具一览

内置 **17 个电力业务工具**，点击名称可直达对应操作说明与口径约定：

| 业务场景 | 工具 | 主要用途 |
| --- | --- | --- |
| **数据采集与工作簿更新** | [导出上网电量](docs/windows-user-guide.md#1-导出上网电量) · [风力预测截图](docs/windows-user-guide.md#风力预测截图)<br>[市场表更新](docs/windows-user-guide.md#2-市场表更新) · [现货价格分析表更新](docs/windows-user-guide.md#现货价格分析表更新)<br>[交易系统信息更新](docs/windows-user-guide.md#21-交易系统信息更新) · [功率调整收益统计表更新](docs/windows-user-guide.md#22-功率调整收益统计表更新) | 抓取上网电量、风力预测与现货市场数据，自动备份并接续更新年度/专题 Excel 工作簿 |
| **电价与断面分析** | [功率调整助手](docs/windows-user-guide.md#3a-功率调整助手) · [广东电价预测](docs/windows-user-guide.md#3-广东电价预测)<br>[电力交易分析](docs/windows-user-guide.md#4-电力交易分析) · [500kV 断面分析](docs/windows-user-guide.md#5-500kv断面分析) | 现货价格概率分析、申报系数推荐与收益统计复算；维护电价数据总表与 D+1~D+15 递推预测，批量生成出力受限报告及 500kV 拓扑断面交互网页 |
| **日报解析与报告生成** | [广东运行日报解析上传](docs/windows-user-guide.md#6-广东运行日报解析上传) · [南方分公司电力市场日报](docs/windows-user-guide.md#6a-南方分公司电力市场日报)<br>[生产经营报告生成](docs/windows-user-guide.md#8-生成报告) | 解析运行日报 PDF 报价分布并上传，自动合成市场日报 PDF（手机/打印版）及每日早报 Word |
| **数据上传与 WPS 写入** | [出清结果汇总上传](docs/windows-user-guide.md#7-出清结果汇总上传) · [私有数据批量上传](docs/windows-user-guide.md#9-私有数据批量上传)<br>[集团每日数据上传](docs/windows-user-guide.md#10-上传集团每日数据) · [WPS/KDocs 写入](docs/windows-user-guide.md#11-wps-写入工具) | 出清文件自动归类汇总与批量上传、集团每日数据上报，以及本地/在线表格定向写入金山文档 |

## 常见问题

<details>
<summary><strong>覆盖安装或升级后，本地账号配置和历史输出数据会丢失吗？</strong></summary>

不会。用户配置、登录态与业务输出目录与程序目录分离存储，通过应用内更新或重新运行 `_windows_x64_setup.exe` 覆盖安装时会自动保留。更换新电脑的迁移步骤见[迁移到另一台 Windows 电脑](docs/windows-user-guide.md#迁移到另一台-windows-电脑)。

</details>

<details>
<summary><strong>遇到登录态失效、Excel 保存失败或 WPS 连不上专用 Chrome 怎么办？</strong></summary>

- **登录态失效 / 跳回登录页**：核对右侧“清能网站账号”密码后重新运行任务，各工具会自动刷新独立登录态（切勿跨工具复制登录文件）。
- **Excel 权限错误 / 保存失败**：先在 Excel 或 WPS 中关闭目标工作簿，确认文件非只读后重试。
- **WPS 无法连接调试端口**：在 WPS 页面重新点击 `Start/open dedicated Chrome` 并确认已登录目标文档。
- 更多排障见[使用指南 · 常见问题](docs/windows-user-guide.md#常见问题)。

</details>

<details>
<summary><strong>任务报错如何反馈能最快定位？</strong></summary>

请先在工具箱窗口内打开 **「运行诊断 / 日志目录」** 找到最新日志中的**最早一条报错**，然后通过[问题反馈表单](https://github.com/a792275829-cpu/ElectricityToolbox-Windows/issues/new/choose)选择对应工具、填写当前版本号并附上报错日志或脱敏截图。

</details>

---

## 源码与维护

源码位于 `main` 分支。开发调试、统一测试、打包与发行流程见[开发与维护流程](docs/maintenance.md)，三层架构与后端开关见[架构参考](docs/architecture.md)，全部文档入口见[文档索引](docs/README.md)。

项目功能来源见[上游仓库](https://github.com/a792275829-cpu/electricity-toolbox-scripts)和[来源说明](NOTICE.md)。
