# Windows 分阶段改进验证记录

## Phase 1

- 共享日历收录 2024–2027 年放假和调休安排，支持按年份读取用户配置。跨 2027 年元旦的 15 天样本中，`calendar_known` 均为 1，`is_workday` 无空值。2027 年日期与国办发明电〔2026〕10 号一致。
- 年度默认工作簿解析依次使用上次选择、当年已有文件和上一年度已有文件。2027 年市场表样本回读了市场值、单位成本、机组数、检修容量及 2026 年 12 月 31 日运行方式，其中 B2 为 0.25，显示格式为 `0.00%`。模板当年表已有上一年末引用行时沿用该行。
- 桌面按需创建 WebView2，断连的残留进程可清理并重启。退出等待设有上限，安装助手未确认取消时保留界面锁定，补丁清理异常保留原始故障。Windows 输出互斥锁由 Python 与 Rust 同时维护，只有创建全局锁遇到拒绝访问时才使用会话内锁。
- 补齐 Tk 销毁时的布局定时器清理、Windows 任务清理重试上限、打包查找 uv 的顺序，以及 CI 标签环境变量传递。

**改动路径**

- `toolbox_calendar.py`、`toolbox_workbook_defaults.py`、`toolbox_platform.py`、`CHANGELOG.md`
- `南方分公司电力市场日报/gd_power_report/workday_calendar.py`、`广东电价预测/gd_price_forecast/calendar_features.py`、`市场表更新/update_market_table.py`
- `现货价格更新/update_spot_prices.py`、`交易系统信息更新/update_transaction_info.py`、`电力工具箱/toolbox/{pages,spot_price_page,transaction_info_page,service_catalog,widgets}.py`、`电力工具箱/toolbox/tasks/process.py`
- `desktop/src-tauri/tauri.conf.json`、`desktop/src-tauri/src/{main,service_tests}.rs`、`desktop/python/{update_ui,windows_delta}.py`、`native/price-xlsx/src/workbook_transaction.rs`
- `.github/workflows/windows-desktop.yml`、`packaging/windows/prepare_payload.py`
- `南方分公司电力市场日报/tests/test_workday_calendar.py`、`电力工具箱/tests/test_{guangdong_experiments,market_table_batch_write,workbook_defaults}.py`、`desktop/tests/python/test_{update_ui,windows_delta,windows_platform,windows_setup}.py`

**验证**

- 修改前的 fast 基线 98/98，desktop 30/30。
- Phase 1 fast 99/99，desktop 30/30，原生 Rust 21/21，桌面 Rust 5/5，源码启动输出 `TOOLBOX_SMOKE=OK`。文档链接检查覆盖 76 个 Markdown 文件，缺失链接 0 个。
- 原生 release 编译成功，使用新二进制执行市场表回读及 Python/Rust 互斥回归，3/3 个模块通过。两份新增共享模块均符合安装载荷收录规则。

## Phase 2

- 清能凭据通过 Windows DPAPI 加密。旧明文账号迁移后，回读并解密核对新配置，再清除七个旧工具配置中的密码字段。各工具保留独立浏览器会话，旧配置业务字段保留。桌面凭据接口通过既有验证逻辑检查账号。
- 市场表校验年度工作表的关键列头。市场表和功率调整收益表的预演在隔离样本上抓取模拟数据并汇总改动，预演前后工作簿字节一致，目录内无新增备份。市场表、预测总表及集团省内数据覆盖前备份，工作簿外部修改触发冲突检查。报表输出先写同目录临时文件，落盘并核查后替换。
- 广东电价接口对瞬态错误最多重试三次，退避期间检查取消。D+1 供需未发布时输出降级警告，鉴权及程序异常沿原错误返回。PDF 回退日志记录阶段、页码及错误类型。环境诊断试写并删除临时探针，增加风力预测脚本检查。
- 校验 500kV 编辑器和校对页资源，排除 WPS 本地登录态，更新文档与日志索引。清理前逐个核查目录树中无文件及重解析点，删除的根目录空临时目录共 129 个。

**改动路径**

- `toolbox_credentials.py`、`toolbox_storage.py`、`toolbox_workbook_commit.py`、`电力工具脚本/private-data-uploader-tool/scripts/qingneng-account.mjs`
- `电力工具箱/toolbox/{service,pages,power_benefit_page,commands,tool_contracts,service_catalog,workflows,diagnostics}.py`、`电力工具箱/toolbox/ui/credentials_panel.py`
- `市场表更新/update_market_table.py`、`功率调整收益统计表更新/update_power_benefit.py`、`集团每日上传/upload_daily_report.py`、`上网电量抓取/export_online_energy.py`、`广东运行日报PDF解析/gd_pdf_tool/{excel_writer,parser}.py`
- `每日生产经营情况汇报自动生成工具/scripts/{fetch_daily_data,fetch_load_compare,fetch_price_board,generate_red_marked_report}.py`、`电力工具脚本/电力交易分析工具/find_output_range_deviation_days.py`
- `广东电价预测/{update_gdfire_data,train_d1_forecast}.py`、`广东电价预测/gd_price_forecast/future_inputs.py`、`packaging/tauri/{prepare_payload,build_support}.py`
- `电力工具箱/tests/test_{credentials,cover_backup_options,daily_pdf_parser,group_upload_safety,guangdong_production,guangdong_retention,page_bindings,power_benefit_update,toolbox,workbook_commit}.py`、`desktop/tests/python/test_service.py`
- `docs/{project-structure,README}.md`、`CHANGELOG.md`

**验证**

- fast 99/99（364.7 秒），desktop 30/30（202.8 秒），原生 Rust 21/21，桌面 Rust 5/5，启动自检 `TOOLBOX_SMOKE=OK`，76 个 Markdown 文件的相对链接全部通过。
- Tk 及业务回归 5/5、桌面凭据接口及 Node 凭据适配 3/3。集团省内数据回读 C2 为 49900、显示格式 `0.00`，备份字节与覆盖前一致。广东电价裁剪后的预测总表回读 96 条记录，覆盖冲突保留最新文件及既有备份。
- 初次并行测试的更新助手共享卸载注册表项，触发一次备份冲突。两套最终验证均通过该用例，后续让这两项 Python 验证依次执行。

**待人工复核**

- 使用实际市场表模板核对列头用语和合并布局，使用测试账号验证清能线上凭据状态。工作区未提供生产模板及测试账号，本轮采用隔离工作簿和模拟网站响应。

## Phase 3

- 广东电价预测复用 D+1 的已备特征，D+2 起计算预测日与约 45 天历史的尾部特征；日期间隔较大时保留滚动特征实际所需的观测。旧式自动选列仍根据全量数据的非空计数选列。测试分别核对 Python 和原生特征后端的 1 天及 15 天预测。
- 500kV 批量运行共用原生 Excel 会话。清洗结果以内存行供断面计算和地图使用，编辑器拓扑也直接传入行数据。勾选交付时输出原命名的 `_500kV去重.xlsx`，再读回逐项核对分析输入；已有同名文件时停止覆盖。
- WPS 读取由 Rust 流式解码目标单元格、共享字符串和数字样式。覆盖命名空间前缀、隐式行与单元格位置、1904 日期历元、时间与时长、公式空串与缺缓存、超过 53 位整数以及浮点精度。每张目标表扫描一次，复杂格式保留 Python 兼容读取。
- 任务中心持久化最近 50 条完成记录，保留来源页、产出、日志和可安全重用的参数。失败或取消后可重试，运行日志完整落盘，实时缓冲上限 512,000 字符，历史运行日志保留 30 天且最多 200 份。任务状态订阅驱动刷新，空闲时无定时检查。
- Tk 和桌面服务同步 500kV 阈值和清洗表交付选项。私有批量上传可设置原始功率预测来源，目录接口每次调用按当前日期计算默认值，出清结果汇总上传的登录目录使用私有上传器目录。

**改动路径**

- `广东电价预测/train_d1_forecast.py`、`电力工具箱/tests/test_guangdong_production.py`
- `500kV断面分析/run_500kv_analysis.py`、`500kV断面分析/src/{analyze_500kv_section_gaps,build_500kv_map_html,deduplicate_500kv_prices,generate_500kv_blockage_map}.py`、`500kV断面分析/tests/test_generate_500kv_blockage_map.py`、`toolbox_section_topology.py`
- `native/price-xlsx/src/{wps_ranges,main,service_main}.rs`、`wps自动/wps_operations.py`、`toolbox_native_excel.py`、`电力工具箱/tests/test_wps_batch_reads.py`
- `电力工具箱/toolbox/{app,runtime,service,ui_tasks,widgets}.py`、`电力工具箱/toolbox/tasks/{engine,models}.py`、`电力工具箱/toolbox/ui/task_center.py`、`desktop/python/service_compat.py`、`toolbox_log_console.py`、`toolbox_storage.py`
- `电力工具箱/toolbox/{commands,page_contracts,tool_contracts,section_analysis_page,private_batch_upload_page,service_catalog,summary_upload_page,workflows}.py`
- `电力工具箱/tests/test_{log_console,private_batch_upload,section_analysis,six_performance,summary_upload_page,tasks,ui_performance}.py`、`desktop/tests/python/test_service.py`、`CHANGELOG.md`

**性能对比**

同机合成样本，三次运行取中位数。预测只计递推阶段，训练和输入准备在计时之外。500kV 旧路径写入并读回清洗表，新路径生成相同的 HTML。WPS 对照旧原生程序提取 XML 片段后由 Python 解析的路径。

| 样本 | 原路径 | 新路径 | 一致性 |
| --- | ---: | ---: | --- |
| 广东 365 天历史，D+1 递推 | 0.0051 秒 | 0.0059 秒 | 96 点，最大绝对差 0 |
| 广东 365 天历史，D+15 递推 | 4.316 秒 | 0.904 秒 | 1,440 点，最大绝对差 0 |
| 500kV，1,500 行 × 96 时点，清洗保留 100 行，无触发断面 | 0.712 秒 | 0.470 秒 | HTML 897,422 字节逐字节一致 |
| 500kV，同规模，99 条断面、9,405 个触发时点 | 1.010 秒 | 0.942 秒 | HTML 1,153,900 字节逐字节一致 |
| WPS，12,000 行来源，5 个区域 | 0.570 秒 | 0.093 秒 | 4,025 个单元格值逐项一致 |

另用拟合后的梯度提升模型分别执行旧全量路径和新递推路径。重新打开两份 D+1 至 D+15 工作簿，逐表回读 1,440 个电价，最大绝对差为 0，电价显示格式均为 `0.00`。

**验证**

- fast 99/99（358.9 秒），desktop 30/30（163.0 秒），原生 Rust 22/22，桌面 Rust 5/5，启动自检 `TOOLBOX_SMOKE=OK`，76 个 Markdown 文件的相对链接全部通过。
- 两轮专项测试分别通过 8/8 和 9/9 个模块，覆盖 500kV 清洗交付回读、WPS 本地取值、任务历史重启后重试、日志轮转、空闲定时器以及页面契约。最终原生 release 重建后，WPS 的 7 个测试全部执行通过。
- 本地原生构建产物位于 `native/price-xlsx/target/release/toolbox-price-xlsx.exe`。历史任务文件位于运行数据根目录的 `.toolbox/task_history.json`，日志位于该数据根目录的 `logs/runs`。

**待人工复核**

- 使用实际 WPS 工作簿复核特殊自定义格式。重试只对能完整保存安全参数的任务开放。登录、WPS 专属配置和含敏感参数的操作从来源页重新发起。
