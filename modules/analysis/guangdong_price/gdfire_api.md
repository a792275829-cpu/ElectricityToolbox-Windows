# 华能广东现货系统数据接口

站点：`https://xhxt.chng.com.cn/gdfire/SpotDecisionSupport/InfoCompare`

## 登录

1. `GET /usercenter/web/pf/login/info/publicKey`
2. 使用返回的 RSA 公钥和 PKCS#1 v1.5 加密密码。
3. `POST /usercenter/web/login`，查询参数：
   - `loginMode=2`
   - `username`
   - `password`（RSA 密文的 Base64）
4. 后续请求复用登录响应设置的 Cookie。

密码不写入脚本、配置或输出文件；更新脚本每次运行时通过隐藏输入读取。

## 已验证的长期更新接口

### 负荷、电源结构和新能源

`GET /gdfire/api/data/net/load`

参数：`startDate`、`endDate`、`provinceAreaId=044`。

返回 `dataNetLoadDTOList`，每个 `loadType` 同时包含日前
`forecastPeriodList` 和实际 `actualPeriodList`，每个有效日期含 96 个十五分钟值。
同一天存在多个版本时，使用 `versionDate` 最新的版本。

### 全省平均节点电价

`GET /gdfire/api/data/price/avg/node/price`

参数：`startDate`、`endDate`。

- `preAvgNodePriceDTOList`：日前全省平均节点电价。
- `rtAvgNodePriceDTOList`：实时全省平均节点电价。
- `preForecastAvgNodePriceDTOList`：日前预测电价，可作为额外预测特征。
- 每条记录包含 `date`、`tvMeta` 和 96 点 `avgNodePrice`。

### 机组检修

`GET /gdfire/api/unit/overhaulInfo`

参数：`startDate`、`endDate`。

返回机组、检修类别、原因、开始和结束时间。该数据不是 96 点曲线，单独保存；
用于建模时应按每个 15 分钟时点判断检修区间是否覆盖，并进一步汇总容量后再合并。

## 已识别但需要按业务参数调用的接口

- `/gdfire/api/data/net/channel`：西电东送通道，需要 `provinceAreaId` 和 `channelIdList`。
- `/gdfire/api/data/net/capacity`：容量信息。
- `/gdfire/api/data/net/market/main`：市场主体/运行信息。
- `/gdfire/api/enter/market/new-energy/query/compare`：新能源对比，POST。
- `/gdfire/api/data/net/ptt/queryPageInfo`：输变电检修信息。
- `/gdfire/api/data/net/block/queryPageInfo`：阻塞信息。
- `/gdfire/api/device/overhaul`：设备检修。
- `/gdfire/api/device/retire`：设备退役。
- `/gdfire/api/section/bound/list`：断面限额。

这些接口的原始结果不应在时间或单位口径未确认前直接拼入训练表。

## 更新命令

```powershell
.venv/Scripts/python.exe "modules/analysis/guangdong_price/update_gdfire_data.py" --date 2026-07-11
```

账号优先使用工具箱保存的统一账号，也兼容本模块或上网电量模块的本地账号配置。业务路径只读取本模块 `config.json`。更新任务检查截至运行日 D 未满 96 个时点的日期，按需补齐总表。

`masterWorkbook`（默认 `输出/广东电价数据总表.xlsx`）、`predictionOutputDir`（默认 `输出/D+1预测`）和 `initialWorkbook`（默认 `输入/广东数据初始总表.xlsx`）均以本模块目录解析相对路径，支持 `~`。预测命令默认与更新任务使用同一总表：

```powershell
.venv/Scripts/python.exe "modules/analysis/guangdong_price/train_d1_forecast.py"
```

预测默认输出 D+1。用 `--forecast-days` 指定 1 至 15 天，例如 `--forecast-days 15` 从 D+1 递推至 D+15。`--input` 和 `--output-dir` 分别覆盖预测输入和输出目录，更新命令用 `--master-workbook` 指定总表。

## 线上模型与自动回退策略

预测入口 `train_d1_forecast.py` 自动在两套 HistGradientBoosting 方案（200 轮、学习率 0.05、15 叶、最小叶样本 40、L2=3、关闭提前停止；仅用 scikit-learn）间切换：

- **当日供需模型（优先）**：预测日 10 类供需曲线齐全、数值有限且 `versionDate` 不晚于快照截止时间时，使用 12 个月当日供需模型（含节假日阶段及供需衍生特征，模型权重 100%）。
- **历史回退模型**：曲线缺失、发布记录缺失、抓取失败或禁用抓取时，使用 3 个月历史供需模型（按 D-1/D-7 同刻对齐），按 25% 模型 + 75% D-1 同刻电价集成。
- 有可用 D+1 快照时，D+1 使用当日供需，D+2 起切换至历史供需模型继续递推。`MAE.json` 的 `forecast_modes` 记录每日实际使用的方案，`mae` 为留出期单日预测误差。

关键 CLI 参数与输出契约：

- `--as-of`：预测基准日 D（默认上海时区当天）；完整日前电价必须更新到 D 才允许生成，历史日期运行不抓取当前接口伪造历史快照。
- `--training-months 0`：默认自动选择 12/3 个月，也可显式指定 正整数月数；`--historical-only` 强制走历史回退模式。
- 输出三列工作簿，每天 96 点；`MAE.json` 记录实际方案、训练窗口、模型权重、回测范围、快照截止时间与回退原因；每次正式抓取的供需快照按运行时刻归档至 `预测日快照/`。
- 如需离线复现多窗口/权重对照实验，可加 `--compare-algorithms --fetch-future-inputs --output-dir <实验目录>`，所有对照产物写入实验目录，不覆盖正式预测结果。
