"""Shared request contracts for the market update and Guangdong forecast."""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from math import isfinite
from types import MappingProxyType
from typing import Callable


def field(key, label, kind="text", default="", **extra):
    return dict(key=key, label=label, kind=kind, default=default, **extra)


@dataclass(frozen=True)
class IntegerField:
    key: str
    label: str
    hint: str
    default: int
    minimum: int
    maximum: int | None = None
    allow_empty: bool = False
    service_hint: str = ""

    def form_field(self):
        return field(self.key, f"{self.label}（{self.hint}）", "number", self.default)

    def parse(self, value, *, from_page=False):
        if not from_page and value == "" and self.allow_empty:
            return self.default  # compatible with previously saved service forms
        try:
            result = Decimal(int(value)) if from_page else Decimal(str(value))
            if not result.is_finite() or not isfinite(float(result)) or result != result.to_integral_value():
                raise InvalidOperation
        except (InvalidOperation, ValueError, TypeError, OverflowError):
            message = self.service_hint if not from_page and self.service_hint else f"{self.label}须为整数。"
            raise ValueError(message) from None
        if self.maximum is not None and not self.minimum <= result <= self.maximum:
            raise ValueError(f"{self.label}必须在 {self.minimum} 至 {self.maximum} 之间")
        if result < self.minimum:
            raise ValueError(self.service_hint or f"{self.label}必须不小于 {self.minimum}")
        return int(result)


TRAINING_MONTHS = IntegerField(
    "training_months", "滚动训练月数", "0 自动，或至少 1", 0, 0,
    service_hint="训练窗口填 0 自动选择，或填写至少 1 个月",
)
FORECAST_DAYS = IntegerField("forecast_days", "预测天数", "1 为 D+1，最多 15 到 D+15", 1, 1, 15, allow_empty=True)
WORKBOOK_PREVIEW_ACTION = ("preview", "预览（不写入）")
POWER_SOURCES = ("不适用", "北京东润环能", "国能日新", "南瑞", "北京华软恒信", "其他", "电力交易平台", "调度OPS平台")


@dataclass(frozen=True)
class ToolContract:
    fields: Callable[[str], list[dict]]
    actions: tuple[tuple[str, str], ...]
    numeric_fields: tuple[IntegerField, ...] = ()

    @property
    def page_fields(self):
        return tuple(item["key"] for item in self.fields(""))

    def normalize(self, action, values, *, from_page=False):
        if action == "predict":
            for entry in self.numeric_fields:
                values[entry.key] = entry.parse(values[entry.key], from_page=from_page)
        return values


def market_fields(day):
    return [
        field("start_date", "基准开始日期", "date", day),
        field("end_date", "基准结束日期", "date", day),
        field("workbook", "市场 Excel", "file", extensions=["xlsx"]),
        field("overwrite", "覆盖非空单元格", "boolean", True),
        field("create_backup", "写入前生成时间戳备份", "boolean", True),
    ]


def forecast_fields(day):
    return [
        field("run_date", "基准日期 D", "date", day),
        field("master_workbook", "数据总表（留空使用现有配置）", "file", extensions=["xlsx"]),
        field("prediction_output_dir", "预测输出目录（留空使用现有配置）", "directory"),
        TRAINING_MONTHS.form_field(),
        FORECAST_DAYS.form_field(),
        field("historical_only", "仅用历史供需", "boolean", False),
    ]


TOOL_CONTRACTS = MappingProxyType({
    "market-table": ToolContract(market_fields, (("run", "开始更新"), WORKBOOK_PREVIEW_ACTION, ("login", "登录"))),
    "guangdong-price": ToolContract(
        forecast_fields, (("update", "补齐数据总表"), ("predict", "运行日前预测"), ("login", "登录")),
        (TRAINING_MONTHS, FORECAST_DAYS),
    ),
})
