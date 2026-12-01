<div align="center">
  <img src="desktop/assets/app-icon-256.png" width="96" height="96" alt="电力工具箱应用图标">
  <h1>电力工作工具箱 · Windows 版</h1>
  <p>导出电量、更新市场表、分析电价和断面、生成日报并批量上传数据。</p>
  <p><strong><a href="https://github.com/a792275829-cpu/ElectricityToolbox-Windows/releases/latest">下载 Windows x64 安装包</a></strong></p>
  <p>适用于 Windows 10 / 11 x64</p>
  <p><a href="#安装与更新">安装指引</a> · <a href="#工具一览">工具一览</a> · <a href="docs/windows-user-guide.md">使用指南</a> · <a href="CHANGELOG.md">更新日志</a> · <a href="https://github.com/a792275829-cpu/ElectricityToolbox-Windows/issues">问题反馈</a></p>
</div>

## 安装与更新

1. 打开[最新发行页](https://github.com/a792275829-cpu/ElectricityToolbox-Windows/releases/latest)，从 **Assets** 下载以 `_windows_x64_setup.exe` 结尾的完整安装包。
2. 退出正在运行的旧版工具箱，运行安装包，然后从开始菜单打开「电力工具箱」。安装包自带应用所需的运行环境。
3. 按任务选择工具。在线取数、上传和 WPS 写入需要相应的业务账号和权限，详见[账号与配置](docs/windows-user-guide.md#首次登录和本地配置)。

后续可在应用内检查更新，安装时保留配置和业务数据。旧版升级、故障排查和数据迁移见 [Windows 使用指南](docs/windows-user-guide.md)及[桌面版说明](desktop/WINDOWS.md#使用边界)。

## 工具一览

| 要做的事 | 工具 |
| --- | --- |
| 采集数据与更新工作簿 | [导出上网电量](docs/windows-user-guide.md#1-导出上网电量) · 风力预测截图 · [市场表更新](docs/windows-user-guide.md#2-市场表更新) · [现货价格分析表更新](现货价格更新/README.md) · [交易系统信息更新](docs/windows-user-guide.md#21-交易系统信息更新) · [功率调整收益统计表更新](功率调整收益统计表更新/README.md) |
| 分析电价与断面 | [广东电价预测](docs/windows-user-guide.md#3-广东电价预测) · [电力交易分析](docs/windows-user-guide.md#4-电力交易分析) · [500kV 断面分析](500kV断面分析/README.md) |
| 处理日报与生成报告 | [广东运行日报解析上传](广东运行日报PDF解析/README.md) · [南方分公司电力市场日报](docs/windows-user-guide.md#6a-南方分公司电力市场日报) · [生产经营报告生成](docs/windows-user-guide.md#8-生成报告) |
| 上传与写入 | [出清结果汇总上传](docs/windows-user-guide.md#7-出清结果汇总上传) · [私有数据批量上传](电力工具脚本/private-data-uploader-tool/README.md) · [集团每日数据上传](docs/windows-user-guide.md#10-上传集团每日数据) · [WPS/KDocs 写入](docs/windows-user-guide.md#11-wps-写入工具) |

## 源码与维护

源码在 `main`。开发和自检见[源码运行](docs/windows-user-guide.md#源码运行)，打包见 [Windows 打包说明](packaging/windows/README.md)，其余开发文档见[文档索引](docs/README.md)。

项目功能来源见[上游仓库](https://github.com/a792275829-cpu/electricity-toolbox-scripts)和[来源说明](NOTICE.md)。
