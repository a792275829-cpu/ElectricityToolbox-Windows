"""Stable tool metadata shared by the task service and the GPUI desktop shell."""
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ToolMetadata:
    tool_id: str
    name: str
    category: str
    description: str


TOOL_METADATA = (
    ToolMetadata("online-energy", "导出上网电量", "数据采集", "抓取并汇总上网电量"),
    ToolMetadata("wind-forecast", "风力预测截图", "数据采集", "抓取连续7个预测日期并生成网站表格样式截图"),
    ToolMetadata("market-table", "市场表更新", "数据采集", "读取市场数据并更新年度表"),
    ToolMetadata("spot-price", "现货价格分析表更新", "数据采集", "可选更新归湖、鮀莲、海风日前及实时24点价格"),
    ToolMetadata("transaction-info", "交易系统信息更新", "数据采集", "按日前 D、实际 D-3 接续更新市场负荷信息"),
    ToolMetadata("power-benefit", "功率调整收益统计表更新", "数据采集", "归湖、鮀莲补齐六列；海风按日期覆盖五列24点数据"),
    ToolMetadata("guangdong-price", "广东电价预测", "数据采集", "抓取广东现货数据并运行日前电价预测（D+1 至 D+15）"),
    ToolMetadata("summary-upload", "出清结果汇总上传", "数据采集", "共用复盘目录，汇总电量或上传出清结果"),
    ToolMetadata("daily-pdf-parser", "广东运行日报解析上传", "数据采集", "解析运行日报并上传 PDF 与报价容量 Excel"),
    ToolMetadata("power-adjust", "功率调整助手", "分析与报告", "清能电价分析、调整系数推荐与申报表导出"),
    ToolMetadata("trade-analysis", "出力受限分析", "分析与报告", "批量生成出力受限分析报告"),
    ToolMetadata("section-analysis", "500kV断面分析", "分析与报告", "清洗节点电价并生成拓扑断面分析网页"),
    ToolMetadata("market-report", "南方分公司电力市场日报", "分析与报告", "生成手机预览版与打印版 PDF"),
    ToolMetadata("report", "早报生成", "分析与报告", "生成生产经营情况报告"),
    ToolMetadata("private-batch-upload", "私有数据批量上传", "上传与写入", "按单元批量上传私有数据，直连网站批量上传接口"),
    ToolMetadata("group-upload", "上传集团每日数据", "上传与写入", "上传能销和省内日报"),
    ToolMetadata("wps-writer", "WPS写入工具", "上传与写入", "将本地或在线表格数据写入金山文档"),
)
