---
name: excel-workbook-safety
description: Enforce workbook copy safety, post-write readback verification, Rust/openpyxl fallback rules, and isolated browser auth state when editing Excel/WPS write tools or native Excel backends.
---

# Excel / WPS 写入与回读安全规程

后端开关与回退边界详见 [docs/architecture.md](../../../docs/architecture.md#3-rust-后端边界与回退口径)，高风险契约与回归入口见 [docs/project-structure.md](../../../docs/project-structure.md#工具页--业务目录)。

## 1. 写入前必守红线

- **精确契约**：中文字段名、日期口径（`D`/`D-1`/`D-2`）、工作表名、单元格范围、字段顺序与输出文件名严禁猜测或擅自改写，优先按标签/日期/表头定位。
- **副本验证**：默认绝不覆盖用户原始工作簿；实验和回归必须使用副本或指定输出路径。
- **独立登录态**：`modules/collectors/online_energy`、`modules/collectors/market_table`、`modules/upload/group_upload`、`modules/upload/wps_writer` 的 `auth_state.json`、锁文件与 `.browser-profile/` 必须各自独立，禁止合并复用，退出后不得遗留锁文件。

## 2. 写后回读验收（不可跳过）

- 写入命令退出码 `0` **不代表成功**。
- 必须重新打开输出工作簿回读关键单元格：核对**值、行列顺序、显示格式（百分比/日期/小数位）、空值与覆盖边界**。
- 用户明确要求「执行真实写入」时，必须完成真实写入并回读核验后才可汇报完成。

## 3. Rust 原生引擎回退原则

- `auto` 模式仅在纯读取/计算不支持时回退 Python；**已进入原生写入后禁止自动切换引擎重试**。
- 涉及复杂合并样式、数组/数据表公式或 ISO 日期时交还 openpyxl。
- 修改原生 Excel/计算逻辑后，至少运行对应 `--module` 回归测试（必要时对照 `TOOLBOX_XLSX_BACKEND=rust` 与 `python`）。
