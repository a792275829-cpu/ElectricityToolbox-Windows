"""Desktop forms; labels and defaults mirror the existing Tk pages."""
from datetime import date, timedelta
from pathlib import Path
from shared.common.file_dialogs import FileDialogState
from shared.excel.workbook_defaults import annual_workbook
from .tool_metadata import TOOL_METADATA
from .tool_contracts import POWER_SOURCES, TOOL_CONTRACTS, WORKBOOK_PREVIEW_ACTION, field


def desktop_catalog(paths):
    today = date.today()
    day = today.isoformat()
    tomorrow = (today + timedelta(days=1)).isoformat()
    yesterday = (today - timedelta(days=1)).isoformat()
    downloads = str(Path.home() / "Downloads")
    work = Path.home() / "Desktop/日常工作"
    f = field
    workbook = lambda key, label, name="": f(key, label, "file", str(work / name) if name else "", extensions=["xlsx"])
    settings_path = getattr(paths, "file_dialog_settings", None)
    settings = FileDialogState(settings_path) if settings_path is not None else None

    def annual_field(key, label, dialog_key):
        return f(key, label, "file", str(annual_workbook(dialog_key, today=today, settings=settings)), extensions=["xlsx"])

    backup = f("create_backup", "写入前生成时间戳备份", "boolean", False)
    forms = {
        "online-energy": ([f("start_date", "开始日期", "date", yesterday), f("end_date", "结束日期", "date", yesterday)],
                          [("run", "开始导出"), ("login", "登录")]),
        "wind-forecast": ([f("run_date", "运行日期", "date", tomorrow)], [("run", "生成截图"), ("login", "登录")]),
        "section-analysis": ([f("files", "节点电价文件（支持批量）", "files", [], extensions=["xlsx"]),
                              f("topology_path", "拓扑名单", "file", str(paths.section_analysis_topology), extensions=["md"]),
                              f("output_root", "结果目录", "directory", downloads), f("threshold", "价差阈值（元/MWh，严格大于）", "number", 80),
                              f("keep_processed", "同时交付清洗工作簿", "boolean", False)], [("run", "开始分析")]),
        "trade-analysis": ([f("files", "出清 Excel（支持批量）", "files", [], extensions=["xlsx"]),
                            f("output_dir", "输出目录", "directory", downloads)], [("run", "开始分析")]),
        "transaction-info": ([annual_field("workbook", "目标工作簿", "transaction_info_workbook"),
                              f("start_date", "日前开始日期（留空补缺并接续）", "date"), f("end_date", "日前结束日期", "date", day),
                              f("overwrite", "覆盖非空单元格", "boolean", True), backup], [("run", "开始更新")]),
        "power-benefit": ([workbook("guihu_workbook", "归湖工作簿", "功率预测调整收益统计-归湖.xlsx"), f("guihu_selected", "更新归湖", "boolean", False),
                           workbook("tuolian_workbook", "鮀莲工作簿", "功率预测调整收益统计-鮀莲(2)(2).xlsx"), f("tuolian_selected", "更新鮀莲", "boolean", False),
                           workbook("haifeng_workbook", "海风工作簿", "海风博弈收益统计-新.xlsx"), f("haifeng_selected", "更新海风（覆盖五列）", "boolean", False),
                           f("start_date", "开始日期（海风覆盖必填）", "date"), f("end_date", "截止日期 D", "date", day),
                           f("overwrite", "覆盖非空单元格", "boolean", True), backup],
                          [("run", "抓取并更新"), WORKBOOK_PREVIEW_ACTION]),
        "spot-price": ([f("start_date", "开始日期", "date", yesterday), f("end_date", "结束日期", "date", day),
                        *[item for key, label in (("guihu", "归湖"), ("tuolian", "鮀莲"), ("haifeng", "海风"))
                          for item in (annual_field(key + "_workbook", label + "工作簿", "spot_price_" + key),
                                       f(key + "_selected", "更新" + label, "boolean", False))],
                        f("overwrite", "覆盖非空单元格", "boolean", True), backup], [("run", "开始更新")]),
        "market-report": ([f("report_date", "报告日期", "date", ""),
                           workbook("day_report", "D 日收益表"),
                           workbook("previous_report", "D-1 日收益表"), workbook("d2_report", "D-2 日收益表"),
                           f("manual_market", "市场预览/修改数据", "json"),
                           f("reuse_preview", "复用预览抓取数据", "boolean", False)], [("run", "生成日报")]),
        "report": ([f("report_date", "报告日期", "date", day), workbook("day_ahead_workbook", "报告日（日前电量/价格）"),
                    workbook("online_workbook", "前一日（上网电量）"), workbook("daily_workbook", "前两日（日清数据）"),
                    f("template_report", "Word 模板（可选）", "file", extensions=["docx"]),
                    f("fetch_data", "抓取网站数据并汇总 Excel", "boolean", True), f("generate_word", "生成 Word 报告", "boolean", True)], [("run", "开始生成")]),
        "daily-pdf-parser": ([f("pdf_path", "运行日报 PDF", "file", extensions=["pdf"]), f("output_path", "输出 Excel（留空按源文件命名）", "save", extensions=["xlsx"]),
                              f("mode", "执行功能", "select", "both", choices=[["both", "解析并上传"], ["parse", "仅解析"], ["upload", "仅上传"]])], [("run", "开始执行")]),
        "summary-upload": ([f("mode", "执行功能", "select", "both", choices=[["summary", "仅汇总"], ["upload", "仅上传"], ["both", "汇总并上传"]]),
                            f("input_dir", "复盘文件夹", "directory", str(Path.home() / "Desktop/复盘" / f"{(today + timedelta(days=1)).month}-{(today + timedelta(days=1)).day}"))], [("preview", "预览上传文件"), ("run", "开始执行")]),
        "group-upload": ([f("files", "能销数据（省内数据由内置模板自动生成）", "files", [], extensions=["xlsx", "xls"]),
                          f("force", "已上传数据也覆盖", "boolean", False)], [("run", "开始上传"), ("login", "登录")]),
        "private-batch-upload": ([f("unit", "上传单元", "select", "海风",
                                    choices=[["海风", "海风"], ["鮀莲", "鮀莲"], ["归湖", "归湖"],
                                             ["东莞", "东莞"], ["汕头", "汕头"], ["海门", "海门"]]),
                                  f("files", "上传文件（每批最多 12 个、合计 10MB）", "files", [],
                                    extensions=["xlsx", "xls", "csv", "pdf", "zip"]),
                                  f("summary_type", "月度结算单类型", "select", "none",
                                    choices=[["none", "非月度结算单"], ["formal", "正式账单"], ["temporary", "临时账单"]]),
                                  f("power_source", "原始功率预测数据来源", "select", POWER_SOURCES[0],
                                    choices=[[source, source] for source in POWER_SOURCES])],
                                 [("run", "开始上传"), ("login", "登录")]),
        "wps-writer": ([f("config", "写入配置", "json", ""),
                        f("selected_indexes", "执行配置序号（从 1 开始，用逗号分隔）", default="1"),
                        f("operation", "在线文档读取参数", "json", "{}")], [("preview", "预览"), ("run", "写入并回读"), ("login", "登录 WPS"), ("status", "刷新登录状态"), ("inspect", "读取文档信息")]),
        "power-adjust": ([f("start_date", "开始日期", "date", yesterday),
                          f("end_date", "结束日期", "date", yesterday),
                          f("guihu_selected", "抓取归湖", "boolean", True),
                          f("tuolian_selected", "抓取鮀莲", "boolean", True),
                          f("haifeng_selected", "抓取海风", "boolean", True)],
                         [("fetch", "开始抓取"), ("login", "登录")]),
    }
    for tool_id, contract in TOOL_CONTRACTS.items():
        forms[tool_id] = (contract.fields(day), contract.actions)
    market_workbook = next(item for item in forms["market-table"][0] if item["key"] == "workbook")
    market_workbook["default"] = str(annual_workbook("market_workbook", today=today, settings=settings))
    for tool_id in ("spot-price", "transaction-info", "daily-pdf-parser", "power-benefit", "report", "market-report", "summary-upload"):
        forms[tool_id][1].append(("login", "登录"))
    notes = {
        "section-analysis": "相邻节点一涨一跌＋价差严格大于阈值＋全天累计至少4个时点；分析时自动按 Excel 标题日期拉取并叠加 500kV 线路检修信息。",
        "transaction-info": "来源口径：日前 D、实际 D-3；目标 Sheet1。优先补已有日期组空值，保留非空值与公式，再从表尾接续。",
        "power-benefit": "归湖、鮀莲按 0–23 点更新 C 原始功率、J 申报功率、K 日前电量、L 日前电价、M 上网电量和 N 实时电价。默认覆盖已有数值并保留公式，取消覆盖后只补空白。海风在所选日期范围内覆盖 C 原始功率、R 申报功率、N 上网电量、M 日前电价和 O 实时电价中已完整发布的值及公式，开始日期必填。",
        "report": "三个 Excel 来源日期依次为 D-1、D、D-2。",
        "power-adjust": "数据隔离保存在用户数据目录「modules/analysis/power_adjust/」。自动复用清能统一账号并自动发现归湖、鮀莲、海风三场站；清能数据按场站保存为可编辑的 Excel，缺失时自动联网补抓；申报表 .xls 走纯 Rust BIFF8 原地补丁并执行写后回读校验。",
    }
    return [dict(id=t.tool_id, name=t.name, category=t.category, description=t.description,
                 fields=forms[t.tool_id][0], actions=[dict(id=k, label=v) for k, v in forms[t.tool_id][1]],
                 notes=notes.get(t.tool_id, "")) for t in TOOL_METADATA]
