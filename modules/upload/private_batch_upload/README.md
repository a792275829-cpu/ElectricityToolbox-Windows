# 私有数据上传工具

从 Windows 工具箱的“出清结果汇总上传”页面选择复盘目录，预览后执行上传；或从“私有数据批量上传”页面按单元直连网站批量上传接口。

实际上传逻辑为 `scripts/upload-private-data.mjs`，纯逻辑（单元清单、分片、multipart 组装、响应归纳）在 `scripts/batch-plan.mjs`。Node 依赖仅作用于本子工具。首次依赖安装由根目录初始化脚本完成（`setup_windows.ps1`）；也可以在本目录运行 `npm install`。

需要命令行预览时，在本目录执行：

```sh
node scripts/upload-private-data.mjs --plan --source "$HOME/Desktop/复盘/5-12"
```

确认预览后可使用 `--execute` 执行真实上传；`--login` 用于重新登录。

## 批量上传模式

```sh
node scripts/upload-private-data.mjs --batch --unit 汕头 \
  --files "/path/日前.xlsx,/path/实时.xlsx"
```

- `--unit`：海风、鮀莲、归湖、东莞、汕头、海门（也接受 金平、潮州、潮安、谢岗 等别名）。
- `--files`：逗号分隔，可重复传多次；脚本按网站限制拆批（最多 12 个文件、合计 10MB）。
- `--summary-type formal|temporary`：上传月度结算单时使用，对应网站的“正式账单／临时账单”。
- `--power-source 北京东润环能|国能日新|南瑞|北京华软恒信|其他`：新能源单元上传原始功率预测数据时的“数据来源”。不传则只固定申报功率预测数据为“调度OPS平台”。
- `--file` 每次接收一个完整路径，可重复传入，适用于文件名含逗号的情况。
- 加上 `--review-only` 只核对本地文件，返回有效数量、历史记录序号、变更和跳过序号以及 `token`。续传时核对这些信息，移除该参数并在相同命令上追加 `--batch-review <token>`。文件或进度改变后必须重新核对。已停用 `--no-verify`。
- 如果核对结果中的 `expired` 列有文件序号，请先在网站确认这些文件未成功导入，再决定是否用 `--batch-review <token>` 提交。指纹默认保留 365 天，可在任务中心修改。过期清理在同范围的下一次确认后执行，待核验记录长期保留。
- `--date YYYY-MM-DD`：接口没回逐文件明细时，用它或文件名里的 `YYYYMMDD` 决定回读日期。
- `--login --batch`：只登录并保存批量上传自己的登录态。

上传直接 `POST /gdfire/api/data/personal/import`（multipart，`files` 字段重复出现，另带 `personalDataTypeSourceMap`）。提交前保存断点，结束后统一回读。回执数量完整、每项均成功且平台逐项唯一匹配时，整批标记为已核验。空数组、明细缺失、成败混合或匹配不唯一的批次保留待核验，不自动重传。文件名日期只能辅助查询，不能单独证明上传成功。网络或登录异常时暂停，恢复时沿用原路径、单元和选项。

`personalDataTypeSourceMap` 是“数据类型 → 来源编码”的 JSON：新能源单元固定带 `DECLARE_POWER_PREDICT: DISPATCH_OPS_PLATFORM`，原始功率预测数据按 `--power-source` 填 `RAW_POWER_PREDICT`（东润 `BEIJING_DR_HN`、国能日新 `GUO_HN_RI_XIN`、南瑞 `NAN_RUI`、华软 `BEIJING_HR_HX`、其他 `OTHER`）。

## 查询数据状态

```sh
node scripts/upload-private-data.mjs --status --unit 汕头 --date 2026-11-05
```

只读，不写入。走页面同款 `GET /gdfire/api/data/personal?startTime=&endTime=&currentTime=&dataTypes=TRADE&dataTypes=POWER_GENERATE&dataTypes=MONTH`（三类要重复传，用逗号串会被接口拒绝），逐条打印数据项、包含机组、数据来源、`已上传／未上传` 与更新时间；日期默认取北京时间当天。

账号由工具箱统一配置。两条上传路径各自保留独立的 `auth_state.json`、锁文件和浏览器目录，可以并行运行：

```text
auth_state.json / auth_state.json.lock / .browser-profile-uploader/   # 目录模式
.batch-upload/auth_state.json / .batch-upload/.browser-profile/                     # 批量上传
```

真实配置及登录态保存在本地忽略目录，不进入版本控制。
