#!/usr/bin/env python
# -*- coding: utf-8 -*-

from __future__ import annotations

import argparse
import math
import subprocess
import sys
import traceback
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from uuid import uuid4

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

WORKSPACE = Path(__file__).resolve().parents[3]
if str(WORKSPACE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE))
from shared.common.cancellation import checkpoint
from shared.native.excel import load_value_workbook, prefetch_workbooks
_DEFAULT_LOAD_VALUE_WORKBOOK = load_value_workbook
from shared.native.write import save_workbook as save_native_workbook
from shared.common.platform import open_path
from shared.native.domain import invoke as invoke_domain, backend_mode, with_native_session
from shared.trade.node_prices import NODE_TIME_SLOTS, collect_node_prices

FILE_TYPE_PATTERNS = {
    "realtime": "实时交易结果查询",
    "dayahead": "日前交易结果查询",
}

MARKET_TITLES = {
    "dayahead": ("日前电量", "日前电价"),
    "realtime": ("实时电量", "实时电价"),
}

MARKET_ORDER = ["dayahead", "realtime"]
TIME_SLOTS = [f"{hour:02d}:00" for hour in range(24)]

STATION_DISPLAY_NAMES = {
    "汕头": "汕头",
    "海门": "海门",
    "东莞": "东莞",
    "海风": "海风",
    "鮀莲": "金平",
    "归湖": "潮安",
}

STATION_ORDER = ["汕头", "海门", "东莞", "海风", "鮀莲", "归湖"]

THIN = Side(style="thin", color="000000")
HEADER_FILL = PatternFill("solid", fgColor="D9E2F3")
UNIT_FILL = PatternFill("solid", fgColor="F2F2F2")
SUMMARY_FILL = PatternFill("solid", fgColor="FFF200")
_FULL_BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
_BODY_FONTS = {False: Font(bold=False), True: Font(bold=True)}
_CENTER = Alignment(horizontal="center", vertical="center")
_HEADER_ALIGN = Alignment(horizontal="center", vertical="center", wrap_text=True)


@dataclass
class UnitData:
    station_key: str
    station_name: str
    unit_name: str
    values: dict[str, dict[str, list["NumericCell"]]] = field(default_factory=dict)


@dataclass(frozen=True)
class NumericCell:
    value: float | None
    number_format: str = "General"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="汇总交易结果 Excel。")
    parser.add_argument("--input-dir", help="原始数据文件夹。")
    parser.add_argument("--output", help="输出 Excel 路径。")
    parser.add_argument(
        "--no-gui",
        action="store_true",
        help="即使未传参数，也直接用命令行模式运行。",
    )
    return parser.parse_args()


def configure_warnings() -> None:
    warnings.filterwarnings(
        "ignore",
        message="Workbook contains no default style, apply openpyxl's default",
        category=UserWarning,
    )


def default_output_path(input_dir: Path) -> Path:
    return input_dir / f"{input_dir.name}_汇总.xlsx"


@with_native_session
def run_summary(
    input_dir: Path,
    output_path: Path,
    logger: Callable[[str], None] | None = None,
) -> Path:
    log = logger or (lambda message: None)

    if not input_dir.exists():
        raise FileNotFoundError(f"输入文件夹不存在：{input_dir}")
    if not input_dir.is_dir():
        raise NotADirectoryError(f"输入路径不是文件夹：{input_dir}")

    log(f"开始扫描文件夹：{input_dir}")
    units = collect_units(input_dir, log)
    node_prices = collect_node_prices(input_dir, log)
    if not units and not node_prices:
        raise ValueError("没有找到可汇总的 Excel 数据，请选择包含交易结果或节点电价文件的文件夹。")

    log(f"共识别 {len(units)} 台机组，开始生成汇总表。")
    checkpoint()
    final_output = write_workbook(units, output_path, log, node_prices=node_prices)
    log(f"汇总完成：{final_output}")
    return final_output


def collect_units(
    input_dir: Path,
    logger: Callable[[str], None],
) -> list[UnitData]:
    station_dirs = sorted(path for path in input_dir.iterdir() if path.is_dir())
    # Accept a station folder itself as well as the usual date/station layout.
    if any(
        not path.name.startswith("~$")
        for pattern in FILE_TYPE_PATTERNS.values()
        for path in input_dir.glob(f"*{pattern}*.xlsx")
    ):
        station_dirs.insert(0, input_dir)

    if backend_mode() != "python" and load_value_workbook is _DEFAULT_LOAD_VALUE_WORKBOOK:
        return _collect_station_units(station_dirs, logger)
    files = [path for station in station_dirs for pattern in FILE_TYPE_PATTERNS.values()
             for path in sorted(station.glob(f"*{pattern}*.xlsx")) if not path.name.startswith("~$")]
    with prefetch_workbooks(files):
        return _collect_station_units(station_dirs, logger)


def _collect_station_units(station_dirs, logger):
    units: dict[tuple[str, str], UnitData] = {}
    sources = {}
    for station_dir in station_dirs:
        checkpoint()
        station_key = station_dir.name
        station_name = STATION_DISPLAY_NAMES.get(station_key, station_key)
        logger(f"处理场站：{station_name}")

        for market, pattern in FILE_TYPE_PATTERNS.items():
            files = sorted(
                path for path in station_dir.glob(f"*{pattern}*.xlsx")
                if not path.name.startswith("~$")
            )
            for file_path in files:
                logger(f"  读取文件：{file_path.name}")
                for unit_name, energy, price in parse_workbook(file_path):
                    key = (station_key, unit_name)
                    source_key = (*key, market)
                    if source_key in sources:
                        raise ValueError(
                            f"{station_name} / {unit_name} / {MARKET_TITLES[market][0]} 来源冲突："
                            f"{sources[source_key]} 与 {file_path}。请仅保留明确选定的一份来源后重试。"
                        )
                    sources[source_key] = file_path
                    unit = units.setdefault(
                        key,
                        UnitData(
                            station_key=station_key,
                            station_name=station_name,
                            unit_name=unit_name,
                        ),
                    )
                    unit.values[market] = {
                        "energy": energy,
                        "price": price,
                    }

    return sort_units(list(units.values()))


def parse_workbook(file_path: Path) -> list[tuple[str, list[NumericCell], list[NumericCell]]]:
    if backend_mode() != "python" and load_value_workbook is _DEFAULT_LOAD_VALUE_WORKBOOK:
        direct = invoke_domain("trading", "summary_parse_file", {
            "path": str(file_path), "filename": file_path.name,
        })
        if isinstance(direct, dict) and "error" in direct:
            raise ValueError(direct["error"])
        if isinstance(direct, dict) and "units" in direct:
            return [
                (
                    item["unit_name"],
                    [NumericCell(**cell) for cell in item["energy"]],
                    [NumericCell(**cell) for cell in item["price"]],
                )
                for item in direct["units"]
            ]
    # 一次打开、一次 iter_rows：native 分支用 value/number_format 字典，
    # Python 回退分支复用同一批 Cell 对象，避免 summary_parse 未命中时重开工作簿。
    workbook = load_value_workbook(file_path, data_only=True, read_only=True)
    try:
        sheets = []
        for worksheet in workbook.worksheets:
            # Some exported files contain stale worksheet dimensions.
            worksheet.reset_dimensions()
            rows = [list(row) for row in worksheet.iter_rows()]
            sheets.append((worksheet.title, rows))
        if backend_mode() != "python":
            payload = [
                {"name": title, "rows": [
                    [{"value": str(cell.value) if not isinstance(cell.value, (str, int, float, bool, type(None))) else cell.value,
                      "number_format": normalize_number_format(cell.number_format)} for cell in row]
                    for row in rows
                ]}
                for title, rows in sheets
            ]
            result = invoke_domain("trading", "summary_parse", {"filename": file_path.name, "sheets": payload})
            if result is not None:
                return [(item["unit_name"], [NumericCell(**cell) for cell in item["energy"]],
                         [NumericCell(**cell) for cell in item["price"]]) for item in result]
        result: list[tuple[str, list[NumericCell], list[NumericCell]]] = []
        for title, rows in sheets:
            header_row = rows[0] if rows else ()
            headers = [str(cell.value or "").strip() for cell in header_row]
            time_col = find_column(headers, "时刻")
            energy_col = find_column(headers, "电量")
            price_col = find_price_column(headers)

            if time_col is None or energy_col is None or price_col is None:
                continue

            energy_by_hour = {}
            price_by_hour = {}
            for row in rows[1:]:
                if len(row) < time_col:
                    continue
                slot = normalize_time(row[time_col - 1].value)
                if slot not in TIME_SLOTS:
                    continue
                if slot in energy_by_hour:
                    raise ValueError(f"{file_path.name} / {title}：时段重复 {slot}，停止汇总")
                try:
                    energy_by_hour[slot] = read_numeric_cell(row[energy_col - 1])
                    price_by_hour[slot] = read_numeric_cell(row[price_col - 1])
                except (IndexError, ValueError, TypeError) as exc:
                    raise ValueError(f"{file_path.name} / {title} / {slot}：电量或电价缺失或无效") from exc

            missing = [slot for slot in TIME_SLOTS if slot not in energy_by_hour]
            if missing:
                raise ValueError(f"{file_path.name} / {title}：缺少时段 {', '.join(missing)}")

            result.append(
                (
                    extract_unit_name(title),
                    [energy_by_hour[slot] for slot in TIME_SLOTS],
                    [price_by_hour[slot] for slot in TIME_SLOTS],
                )
            )
        return result
    finally:
        workbook.close()


def find_column(headers: list[str], keyword: str) -> int | None:
    for index, header in enumerate(headers, start=1):
        if keyword in header:
            return index
    return None


def find_price_column(headers: list[str]) -> int | None:
    return find_column(headers, "结算电价") or find_column(headers, "出清电价")


def normalize_time(value: object) -> str:
    text = str(value or "").strip()
    if ":" not in text:
        return text
    hour, minute = text.split(":", 1)
    if not hour.isdigit():
        return text
    return f"{int(hour):02d}:{minute[:2]}"


def extract_unit_name(sheet_name: str) -> str:
    import re

    match = re.search(r"#(\d+)", sheet_name)
    if match:
        return f"{int(match.group(1))}号机"
    return sheet_name.strip()


def to_float(value: object) -> float:
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    return float(str(value).replace(",", "").strip())


def read_numeric_cell(cell) -> NumericCell:
    if cell.value is None or (isinstance(cell.value, str) and not cell.value.strip()):
        raise ValueError("数值为空")
    number_format = normalize_number_format(cell.number_format)
    if number_format == "General" and isinstance(cell.value, str):
        number_format = infer_text_number_format(cell.value)
    value = to_float(cell.value)
    if not math.isfinite(value):
        raise ValueError("数值必须有限")
    return NumericCell(value, number_format)


def normalize_number_format(value: object) -> str:
    """Return the format code expected by openpyxl's cell style descriptor."""
    if isinstance(value, str):
        return value or "General"

    # Some third-party generated workbooks expose the parsed NumberFormat
    # object instead of its format-code string through Cell.number_format.
    format_code = getattr(value, "formatCode", None)
    if isinstance(format_code, str) and format_code:
        return format_code
    return "General"


def infer_text_number_format(value: str) -> str:
    text = value.replace(",", "").strip()
    if "." not in text:
        return "General"
    decimal_part = text.split(".", 1)[1]
    if decimal_part.isdigit():
        return f"0.{''.join('0' for _ in decimal_part)}"
    return "General"


def sort_units(units: list[UnitData]) -> list[UnitData]:
    if backend_mode() == "rust":
        result = invoke_domain("trading", "unit_order", {"units": [{"station_key": unit.station_key, "unit_name": unit.unit_name} for unit in units], "station_order": STATION_ORDER})
        if result is not None:
            return [units[index] for index in result]
    station_rank = {name: index for index, name in enumerate(STATION_ORDER)}

    def unit_rank(name: str) -> tuple[int, str]:
        import re

        match = re.match(r"^(\d+)号机$", name)
        if match:
            return (int(match.group(1)), name)
        return (9999, name)

    return sorted(
        units,
        key=lambda unit: (
            station_rank.get(unit.station_key, 9999),
            unit_rank(unit.unit_name),
        ),
    )


def write_workbook(
    units: list[UnitData],
    output_path: Path,
    logger: Callable[[str], None],
    *,
    node_prices=None,
) -> Path:
    workbook = Workbook()
    grouped: dict[str, list[UnitData]] = {}
    for unit in units:
        grouped.setdefault(unit.station_name, []).append(unit)

    station_names = ordered_station_names(grouped)
    for index, station_name in enumerate(station_names):
        worksheet = workbook.active if index == 0 else workbook.create_sheet()
        worksheet.title = safe_sheet_title(station_name, workbook)
        worksheet.freeze_panes = "B5"
        write_station_block(worksheet, 1, station_name, grouped[station_name], include_station_title=False)
        set_widths(worksheet)
        logger(f"已生成工作表：{worksheet.title}")

    if node_prices:
        if not station_names:
            workbook.remove(workbook.active)
        write_node_price_sheets(workbook, node_prices)
        sheet_names = "、".join(title for _, title, _ in NODE_PRICE_SHEETS)
        logger(f"已生成工作表：{sheet_names}（96 点，单位元/MWh）")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    final_path = save_workbook_with_fallback(workbook, output_path)
    logger(f"输出文件：{final_path}")
    return final_path


NODE_PRICE_GROUPS = ("全省", "煤核", "气机", "海风", "光伏", "清远")
NODE_PRICE_SHEETS = (
    ("日前", "日前节点电价汇总", 2),
    ("实时", "实时节点电价汇总", 3),
)


def write_node_price_sheets(workbook: Workbook, node_prices) -> None:
    fill = PatternFill("solid", fgColor="92D050")
    for market, sheet_title, start_row in NODE_PRICE_SHEETS:
        worksheet = workbook.create_sheet(sheet_title)
        worksheet.freeze_panes = "B2"
        style_header(worksheet.cell(1, 1, "元/MWh"))
        for column, slot in enumerate(NODE_TIME_SLOTS, 2):
            style_header(worksheet.cell(1, column, slot))
        result = node_prices.get(market)
        group_values = (
            {
                "全省": result.province_prices,
                "海风": result.prices,
                **result.group_prices,
            }
            if result
            else {}
        )
        for index, group in enumerate(NODE_PRICE_GROUPS):
            row = start_row + index * 2
            style_body(worksheet.cell(row, 1, f"{group}{market}"), bold=False)
            values = group_values.get(group, ())
            for column in range(2, len(NODE_TIME_SLOTS) + 2):
                cell = worksheet.cell(row, column)
                style_body(cell, bold=False)
                cell.number_format = "0.00"
                if values:
                    cell.value = values[column - 2]
                    cell.fill = fill
        worksheet.cell(15, 1, f"{market}来源日期")
        worksheet.cell(15, 2, result.day.isoformat() if result else "未提供")
        set_widths(worksheet)
        worksheet.column_dimensions["A"].width = 16


def verify_node_price_sheet(expected, actual) -> None:
    if (actual.max_row, actual.max_column) != (expected.max_row, expected.max_column):
        raise ValueError(f"{expected.title}回读：工作表尺寸不一致")
    for expected_row, actual_row in zip(expected.iter_rows(), actual.iter_rows()):
        for source, saved in zip(expected_row, actual_row):
            matches = source.value == saved.value
            if type(source.value) in (float, int) and type(saved.value) in (float, int):
                matches = math.isclose(source.value, saved.value, rel_tol=1e-14)
            saved_format = getattr(saved, "number_format", None) or "General"
            if not matches or source.number_format != saved_format:
                raise ValueError(f"{expected.title}回读：{source.coordinate} 的值或格式不一致")


def ordered_station_names(groups: dict[str, list[UnitData]]) -> list[str]:
    ordered: list[str] = []
    for station_key in STATION_ORDER:
        station_name = STATION_DISPLAY_NAMES.get(station_key, station_key)
        if station_name in groups:
            ordered.append(station_name)
    for station_name in groups:
        if station_name not in ordered:
            ordered.append(station_name)
    return ordered


def write_station_block(
    worksheet,
    start_row: int,
    station_name: str,
    units: list[UnitData],
    include_station_title: bool = True,
) -> int:
    total_cols = 1 + len(units) * 5
    header_row = start_row

    if include_station_title:
        worksheet.merge_cells(start_row=start_row, start_column=1, end_row=start_row, end_column=total_cols)
        title_cell = worksheet.cell(start_row, 1, station_name)
        title_cell.font = Font(bold=True, size=12)
        title_cell.alignment = Alignment(horizontal="center", vertical="center")
        title_cell.fill = UNIT_FILL
        add_border_row(worksheet, start_row, total_cols)
        header_row = start_row + 1

    worksheet.cell(header_row, 1, "时刻")
    style_header(worksheet.cell(header_row, 1))
    worksheet.merge_cells(start_row=header_row, start_column=1, end_row=header_row + 2, end_column=1)

    for market_index, market in enumerate(MARKET_ORDER):
        base_col = 2 + market_index * (len(units) * 2 + 1)
        end_col = base_col + len(units) * 2 - 1

        worksheet.merge_cells(
            start_row=header_row,
            start_column=base_col,
            end_row=header_row,
            end_column=end_col,
        )
        market_cell = worksheet.cell(
            header_row,
            base_col,
            "日前数据" if market == "dayahead" else "实时数据",
        )
        market_cell.font = Font(bold=True, size=11)
        market_cell.alignment = Alignment(horizontal="center", vertical="center")
        market_cell.fill = UNIT_FILL
        for merge_col in range(base_col, end_col + 1):
            worksheet.cell(header_row, merge_col).border = full_border()

        col = base_col
        for unit in units:
            worksheet.merge_cells(
                start_row=header_row + 1,
                start_column=col,
                end_row=header_row + 1,
                end_column=col + 1,
            )
            unit_cell = worksheet.cell(header_row + 1, col, unit.unit_name)
            unit_cell.font = Font(bold=True, size=11)
            unit_cell.alignment = Alignment(horizontal="center", vertical="center")
            unit_cell.fill = UNIT_FILL
            for merge_col in range(col, col + 2):
                worksheet.cell(header_row + 1, merge_col).border = full_border()

            sub_headers = [
                f"{MARKET_TITLES[market][0]}\n（MWh）",
                f"{MARKET_TITLES[market][1]}\n（元/MWh）",
            ]
            for offset, title in enumerate(sub_headers):
                style_header(worksheet.cell(header_row + 2, col + offset, title))
            col += 2

        if market_index < len(MARKET_ORDER) - 1:
            gap_col = end_col + 1
            for row_index in range(header_row, header_row + 3):
                gap_cell = worksheet.cell(row_index, gap_col, "")
                gap_cell.border = full_border()
                gap_cell.fill = UNIT_FILL if row_index < header_row + 2 else HEADER_FILL

    data_start = header_row + 3
    for index, slot in enumerate(TIME_SLOTS):
        style_body(worksheet.cell(data_start + index, 1, slot), bold=False)

    for market_index, market in enumerate(MARKET_ORDER):
        base_col = 2 + market_index * (len(units) * 2 + 1)
        col = base_col
        for unit in units:
            energy = get_series(unit, market, "energy")
            price = get_series(unit, market, "price")

            for offset, values in enumerate([energy, price]):
                for row_offset, source_cell in enumerate(values):
                    body_cell = worksheet.cell(data_start + row_offset, col + offset, source_cell.value)
                    style_body(body_cell, bold=False)
                    body_cell.number_format = normalize_number_format(source_cell.number_format)
            col += 2

        if market_index < len(MARKET_ORDER) - 1:
            gap_col = base_col + len(units) * 2
            for row_index in range(data_start, data_start + len(TIME_SLOTS)):
                worksheet.cell(row_index, gap_col).border = full_border()

    return data_start + len(TIME_SLOTS) - 1


def safe_sheet_title(station_name: str, workbook: Workbook) -> str:
    invalid_chars = set('[]:*?/\\')
    cleaned = "".join(char for char in station_name if char not in invalid_chars).strip() or "Sheet"
    base = cleaned[:31]
    title = base
    index = 2
    existing = set(workbook.sheetnames)
    while title in existing:
        suffix = f"_{index}"
        title = f"{base[:31 - len(suffix)]}{suffix}"
        index += 1
    return title


def get_series(unit: UnitData, market: str, kind: str) -> list[NumericCell]:
    market_values = unit.values.get(market)
    if not market_values:
        return [NumericCell(None) for _ in TIME_SLOTS]
    return market_values[kind]


def style_header(cell) -> None:
    cell.font = _BODY_FONTS[True]
    cell.alignment = _HEADER_ALIGN
    cell.fill = HEADER_FILL
    cell.border = full_border()


def style_body(cell, bold: bool) -> None:
    cell.font = _BODY_FONTS[bold]
    cell.alignment = _CENTER
    cell.border = full_border()


def add_border_row(worksheet, row: int, total_cols: int) -> None:
    for col in range(1, total_cols + 1):
        worksheet.cell(row, col).border = full_border()


def full_border() -> Border:
    return _FULL_BORDER


def set_widths(worksheet) -> None:
    worksheet.column_dimensions["A"].width = 10
    for col in range(2, worksheet.max_column + 1):
        worksheet.column_dimensions[get_column_letter(col)].width = 12
    for row in range(1, worksheet.max_row + 1):
        worksheet.row_dimensions[row].height = 24


def save_workbook_with_fallback(workbook: Workbook, output_path: Path) -> Path:
    try:
        save_workbook_atomically(workbook, output_path)
        return output_path
    except PermissionError:
        fallback_path = output_path.with_name(f"{output_path.stem}_new{output_path.suffix}")
        save_workbook_atomically(workbook, fallback_path)
        return fallback_path


def sanitize_workbook_number_formats(workbook: Workbook) -> int:
    """Replace invalid objects in openpyxl's custom number-format table."""
    formats = getattr(workbook, "_number_formats", None)
    if formats is None:
        return 0

    normalized = [normalize_number_format(value) for value in formats]
    replacement_count = sum(
        not isinstance(value, str) or value != normalized_value
        for value, normalized_value in zip(formats, normalized)
    )
    if replacement_count:
        # Preserve list positions because cell style IDs refer to these indexes.
        workbook._number_formats = type(formats)(normalized)
    return replacement_count


def save_workbook_atomically(workbook: Workbook, output_path: Path) -> None:
    """Publish a workbook only after a complete file can be reopened."""
    temporary_path = output_path.with_name(
        f".{output_path.stem}.{uuid4().hex}.tmp{output_path.suffix}"
    )
    try:
        sanitize_workbook_number_formats(workbook)
        save_native_workbook(workbook, temporary_path)
        verification = load_workbook(temporary_path, read_only=True, data_only=False)
        try:
            if not verification.sheetnames:
                raise ValueError("生成的汇总工作簿不包含任何工作表")
            for _, sheet_name, _ in NODE_PRICE_SHEETS:
                if sheet_name in workbook.sheetnames:
                    verify_node_price_sheet(workbook[sheet_name], verification[sheet_name])
        finally:
            verification.close()
        temporary_path.replace(output_path)
    finally:
        temporary_path.unlink(missing_ok=True)


def run_cli(args: argparse.Namespace) -> int:
    configure_warnings()
    if not args.input_dir:
        print("命令行模式下需要传 --input-dir", file=sys.stderr)
        return 1

    input_dir = Path(args.input_dir)
    output_path = Path(args.output) if args.output else default_output_path(input_dir)
    final_output = run_summary(
        input_dir=input_dir,
        output_path=output_path,
        logger=print,
    )
    print(f"已生成：{final_output}")
    return 0


def main() -> int:
    return run_cli(parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
