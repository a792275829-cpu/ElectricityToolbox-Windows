from __future__ import annotations

import re
from colorsys import hls_to_rgb, rgb_to_hls
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
from math import isfinite
from pathlib import Path
from typing import Any, Iterable
from xml.etree import ElementTree

from gd_power_report.workbook_reader import (
    cached_workbook,
    load_comparison_workbook,
    load_workbook,
    reuse_workbook_inputs,
)
from gd_power_report.workbook_reader import sheet_timeline_cache
from shared.native.domain import backend_mode, invoke, with_native_session
from shared.native.excel import native_session_ready
from openpyxl.cell.cell import MergedCell
from openpyxl.styles.colors import COLOR_INDEX
from openpyxl.utils import column_index_from_string, get_column_letter, range_boundaries
from openpyxl.worksheet._read_only import ReadOnlyWorksheet


SHEET_NAME = "新快报"
ENERGY_METRICS_SHEET_NAME = "新"
REPORT_SHEET_ALIASES = ("新",)
# Source workbooks label the day-ahead paragraph either "一、日前市场简析" or
# the shorter "日前简析："; neither string contains the other, so match both.
DAY_NARRATIVE_MARKERS = ("日前简析", "日前市场简析")
DAY_NARRATIVE_LABEL = "日前市场简析／日前简析"
FALLBACK_SHEET_PREFIX = "快报"
DAY_AHEAD_RANGE = "A6:Q66"
REALTIME_RANGE = "A68:Q84"
NEW_DAY_AHEAD_RANGE = "A4:U71"
NEW_REALTIME_RANGE = "A73:U89"
ERROR_VALUES = {"#DIV/0!", "#REF!", "#NAME?", "#VALUE!", "#N/A", "#NUM!", "#NULL!"}
WORKBOOK_DATE_RE = re.compile(r"分公司(?P<year>\d{4})\.(?P<month>\d{1,2})\.(?P<day>\d{1,2})")

# _display_value's static pieces: the date-title map and the two number-format
# regexes are rebuilt/compiled per cell otherwise. _NUMBER_FORMAT_CACHE maps a
# format string to its parsed (percent decimals, placeholder match, custom flag).
_DISPLAY_TITLE_FORMATS = {
    "分公司日前出清复盘": "分公司日前出清复盘",
    "火电分时明细": "火电分时明细",
    "新能源分时明细": "新能源分时明细",
    "分公司实时出清复盘": "分公司实时出清复盘",
}
_PERCENT_DECIMALS_RE = re.compile(r"\.([0#]+)%")
_NUMBER_PLACEHOLDER_RE = re.compile(r"([#0?][#0?,]*)(?:\.([0#?]+))?")
_NUMBER_FORMAT_CACHE: dict[str, tuple[int, Any, bool]] = {}


def _number_format_info(number_format: Any) -> tuple[int, Any, bool]:
    key = str(number_format)
    info = _NUMBER_FORMAT_CACHE.get(key)
    if info is None:
        decimals_match = _PERCENT_DECIMALS_RE.search(key)
        format_section = str(number_format or "General").split(";", 1)[0]
        info = (
            len(decimals_match.group(1)) if decimals_match else 0,
            _NUMBER_PLACEHOLDER_RE.search(format_section),
            key.lower() != "general",
        )
        _NUMBER_FORMAT_CACHE[key] = info
    return info


def _is_day_narrative(value: Any) -> bool:
    text = str(value or "")
    return any(marker in text for marker in DAY_NARRATIVE_MARKERS)


def _is_new_report_layout(sheet: Any) -> bool:
    if sheet.title != ENERGY_METRICS_SHEET_NAME:
        return False
    headers = (
        ("A6", "南方分公司"), ("K6", "日前出清"),
        ("Q6", "当日合计"), ("U7", "盈亏"),
        ("A30", "新能源"), ("M30", "日前全电量"), ("U31", "盈亏"),
        ("A43", "时刻"), ("B43", "分公司火电"),
    )
    if not isinstance(sheet, ReadOnlyWorksheet):
        return all(_normalized_label(sheet[address].value) == label for address, label in headers)
    rows = list(sheet.iter_rows(min_row=6, max_row=43, max_col=21, values_only=True))
    if len(rows) != 38:
        return False
    return all(
        _normalized_label(rows[row - 6][column - 1]) == label
        for address, label in headers
        for column, row, _, _ in (range_boundaries(address),)
    )


def _looks_like_benefit_template(sheet: Any) -> bool:
    """按 A6/A2 日期 + 分公司汇总行 + 日前出清电量/电价表头识别收益模板。

    源表偶尔会把 A4 日前简析段落清空，但下方收益表格仍完整，因此识别不能
    依赖简析段落（与 mac v0.1.32 的识别口径一致）。
    """
    summary_row = _find_company_summary_row(sheet)
    return bool(
        (_as_date(sheet["A6"].value) or _as_date(sheet["A2"].value))
        and summary_row is not None
        and all(
            _find_header_column_by_hierarchy(
                sheet, "日前出清", (metric,), before_row=summary_row
            ) is not None
            for metric in ("电量", "电价")
        )
    )


def _looks_like_report_sheet(sheet: Any) -> bool:
    if _looks_like_benefit_template(sheet):
        return True
    # 旧版快报没有收益汇总区，仍按日前简析 + 实时简析段落识别。
    if not _is_day_narrative(sheet["A4"].value) or int(sheet.max_column or 0) < 17:
        return False
    return _has_realtime_section(sheet)


def _has_realtime_section(sheet: Any) -> bool:
    return any(
        isinstance(sheet.cell(row, 1).value, str)
        and "实时市场简析" in sheet.cell(row, 1).value
        for row in range(1, min(int(sheet.max_row or 1), 200) + 1)
    )


def _has_realtime_section_light(sheet: Any) -> bool | None:
    """``_has_realtime_section`` for a streaming handle; ``None`` when unsure."""
    try:
        last_row = min(int(sheet.max_row or 200), 200)
        for row in sheet.iter_rows(min_row=1, max_row=last_row, max_col=1, values_only=True):
            value = row[0] if row else None
            if isinstance(value, str) and "实时市场简析" in value:
                return True
        return False
    except Exception:
        return None


def _looks_like_report_sheet_light(sheet: Any) -> bool | None:
    """Streaming equivalent of ``_looks_like_report_sheet``.

    Only the structural conditions that are cheap on a read-only handle are
    checked. Sheets whose recognition needs the merged benefit-template scan
    (empty A4), or handles that reject the streaming reads, return ``None`` so
    the caller keeps the full parser and its error messages untouched.
    """
    try:
        if int(sheet.max_column or 0) < 17:
            return False
        if not _is_day_narrative(sheet["A4"].value):
            return None
        return _has_realtime_section_light(sheet)
    except Exception:
        return None


def _select_report_sheet_light(workbook: Any) -> Any | None:
    """Pick the report sheet from a read-only handle without a full parse.

    Mirrors ``_select_report_sheet`` for the current template (``新快报`` and the
    ``新`` alias every current workbook uses). ``快报*`` legacy workbooks, and
    anything the streaming checks cannot confirm, return ``None`` so the caller
    falls back to the full parser instead of guessing.
    """
    names = list(workbook.sheetnames)
    if ENERGY_METRICS_SHEET_NAME in names and _is_new_report_layout(workbook[ENERGY_METRICS_SHEET_NAME]):
        return workbook[ENERGY_METRICS_SHEET_NAME]
    if SHEET_NAME in names:
        return workbook[SHEET_NAME]
    for name in REPORT_SHEET_ALIASES:
        if name not in names:
            continue
        verdict = _looks_like_report_sheet_light(workbook[name])
        if verdict:
            return workbook[name]
        if verdict is None:
            return None
    return None


def _missing_narrative_sheets(workbook: Any) -> list[str]:
    """Report-shaped sheets whose only defect is an empty A4 day narrative.

    Real clearing workbooks occasionally reach the toolbox with the day-ahead
    paragraph cleared (rows 3-5 empty) while the tables below stay intact.
    Naming that defect is far more actionable than claiming no report sheet
    exists, so keep the detection strict and explain the gap instead.
    """

    names: list[str] = []
    for name in workbook.sheetnames:
        if name != SHEET_NAME and name not in REPORT_SHEET_ALIASES and not name.strip().startswith(
            FALLBACK_SHEET_PREFIX
        ):
            continue
        sheet = workbook[name]
        if int(sheet.max_column or 0) < 17:
            continue
        if _is_day_narrative(sheet["A4"].value):
            continue
        # 收益模板即使缺 A4 简析也能被 _looks_like_report_sheet 识别，
        # 不应再被误报为「缺少简析段落」。
        if _looks_like_benefit_template(sheet):
            continue
        if _has_realtime_section(sheet):
            names.append(name)
    return names


def _select_report_sheet(workbook: Any, preferred: str | None = None) -> Any:
    if preferred:
        if preferred not in workbook.sheetnames:
            raise ValueError(f"出清情况 Excel 缺少工作表：{preferred}")
        return workbook[preferred]
    if ENERGY_METRICS_SHEET_NAME in workbook.sheetnames and _is_new_report_layout(workbook[ENERGY_METRICS_SHEET_NAME]):
        return workbook[ENERGY_METRICS_SHEET_NAME]
    if SHEET_NAME in workbook.sheetnames:
        return workbook[SHEET_NAME]
    for name in REPORT_SHEET_ALIASES:
        if name in workbook.sheetnames and _looks_like_report_sheet(workbook[name]):
            return workbook[name]
    candidates = [
        workbook[name]
        for name in workbook.sheetnames
        if name.strip().startswith(FALLBACK_SHEET_PREFIX)
        and _looks_like_report_sheet(workbook[name])
    ]
    if not candidates:
        missing = _missing_narrative_sheets(workbook)
        if missing:
            labels = "、".join(f"“{name}”" for name in missing)
            raise ValueError(
                f"出清情况 Excel 的{labels}工作表缺少“{DAY_NARRATIVE_LABEL}”段落（A4 为空），"
                "请在源表补齐当日日前简析后再生成日报"
            )
        raise ValueError(
            f"出清情况 Excel 缺少可识别的日报工作表：{SHEET_NAME}或最新版快报"
        )

    def version_key(sheet: Any) -> tuple[int, int]:
        match = re.search(r"\((\d+)\)\s*$", sheet.title)
        version = int(match.group(1)) if match else 0
        return version, workbook.sheetnames.index(sheet.title)

    return max(candidates, key=version_key)


def _is_excel_error(value: Any) -> bool:
    return isinstance(value, str) and value.strip().upper() in ERROR_VALUES


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if _is_excel_error(value):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _meaningful_number(value: Any) -> float | None:
    number = _number(value)
    if number is None or abs(number) < 1e-9:
        return None
    return number


def _difference(current: float | None, comparison: float | None) -> float | None:
    if current is None or comparison is None:
        return None
    return current - comparison


def _day_ahead_energy_metrics(workbook: Any) -> tuple[float | None, float | None]:
    """Read day-ahead energy price and fee from the day recap company row."""

    new_sheet = workbook[ENERGY_METRICS_SHEET_NAME] if ENERGY_METRICS_SHEET_NAME in workbook.sheetnames else None
    sheet = new_sheet if new_sheet is not None and _is_new_report_layout(new_sheet) else next(
        (workbook[name] for name in (SHEET_NAME, ENERGY_METRICS_SHEET_NAME, "分公司")
         if name in workbook.sheetnames and _find_company_summary_row(workbook[name]) is not None),
        None,
    )
    if sheet is None:
        return None, None
    metrics = _day_ahead_summary_metrics(sheet)
    return metrics["long_term_energy_price"], metrics["electricity_fee"]


def _realtime_energy_totals(sheet: Any) -> tuple[float | None, float | None]:
    timeline = _native_timeline(sheet)
    if timeline is None:
        _, realtime_range = _reference_appendix_ranges(sheet)
    else:
        _, realtime_range = timeline["ranges"]
    _, start, _, end = range_boundaries(realtime_range)
    if timeline is not None and "realtime_energy_rows" in timeline:
        rows = timeline["realtime_energy_rows"]
        if rows is None:
            return None, None
        thermal, renewable = rows
    else:
        labels = ("分公司火电", "分公司新能源")
        matches = {label: [] for label in labels}
        for row in range(start, end + 1):
            label = _normalized_label(sheet.cell(row, 1).value)
            if label in matches:
                matches[label].append(row)
        if any(len(matches[label]) != 1 for label in labels):
            return None, None
        thermal, renewable = (matches[label][0] for label in labels)
    if backend_mode() == "rust":
        top = max(1, start - 3)
        width = min(int(sheet.max_column or 1), 80)
        totals = invoke("market_payload", "realtime_energy", {
            **_recap_grid(sheet, top, thermal, width), "first_child": start - top,
            "values": [_recap_values(sheet, row, width) for row in (thermal, renewable)],
        })
        if totals is not None:
            return _number(totals[0]), _number(totals[1])

    energy_column = _find_header_column_by_hierarchy(
        sheet, "实时", ("电量",), before_row=thermal, after_row=start
    )
    if energy_column is None:
        return None, None
    price_column = None
    for label in _REALTIME_ALIASES["net_price"]:
        price_column = _find_standalone_header_column(sheet, label, before_row=thermal)
        if price_column is not None:
            break
    total_energy = 0.0
    total_amount = 0.0
    for row in (thermal, renewable):
        energy = _number(sheet.cell(row, energy_column).value)
        if energy is None:
            return None, None
        if abs(energy) < 1e-9:
            continue
        price = _number(sheet.cell(row, price_column).value) if price_column is not None else None
        if price is None:
            return None, None
        total_energy += energy
        total_amount += energy * price
    if abs(total_energy) >= 1e-9:
        return total_amount / total_energy, total_amount / 1000
    return None, None


def _energy_comparison_metrics(
    workbook: Any,
    realtime_day_ahead_workbook: Any | None = None,
) -> dict[str, float | None]:
    """Read energy metrics, using a separate same-date workbook for realtime deltas."""

    day_ahead_price, day_ahead_fee = _day_ahead_energy_metrics(workbook)
    realtime_price = None
    realtime_fee = None
    if ENERGY_METRICS_SHEET_NAME in workbook.sheetnames:
        sheet = workbook[ENERGY_METRICS_SHEET_NAME]
        realtime_price, realtime_fee = _realtime_energy_totals(sheet)
    realtime_day_ahead_price = None
    realtime_day_ahead_fee = None
    if realtime_day_ahead_workbook is not None:
        realtime_day_ahead_price, realtime_day_ahead_fee = (
            _day_ahead_energy_metrics(realtime_day_ahead_workbook)
        )

    return {
        "day_ahead_price": day_ahead_price,
        "day_ahead_fee": day_ahead_fee,
        "realtime_price": realtime_price,
        "realtime_fee": realtime_fee,
        "realtime_day_ahead_price": realtime_day_ahead_price,
        "realtime_day_ahead_fee": realtime_day_ahead_fee,
    }


def _workbook_energy_date(workbook: Any, source: Path) -> date | None:
    if ENERGY_METRICS_SHEET_NAME in workbook.sheetnames:
        sheet = workbook[ENERGY_METRICS_SHEET_NAME]
        detected = _day_sheet_date(sheet) if _is_new_report_layout(sheet) else _as_date(sheet["A6"].value)
        if detected is not None:
            return detected
    if "分公司" in workbook.sheetnames:
        detected = _as_date(workbook["分公司"]["A2"].value)
        if detected is not None:
            return detected
    match = WORKBOOK_DATE_RE.search(source.name)
    if not match:
        return None
    return date(int(match["year"]), int(match["month"]), int(match["day"]))


def _realtime_day_ahead_workbook(
    current_source: Path,
    realtime_date: date | None,
    preferred_path: str | Path | None,
) -> tuple[Any | None, Path | None]:
    """Find the same-date workbook for independent price and market metrics."""

    if realtime_date is None:
        return None, None
    candidates: list[Path] = []
    if preferred_path and str(preferred_path).strip():
        candidates.append(Path(preferred_path).expanduser().resolve())
    detected = find_company_clearing_workbook(realtime_date, current_source.parent)
    if detected is not None:
        candidates.append(detected.resolve())

    seen: set[Path] = set()
    for candidate in candidates:
        if candidate in seen or candidate == current_source or not candidate.is_file():
            continue
        seen.add(candidate)
        cached = cached_workbook(candidate, data_only=True, read_only=False)
        if cached is not None:
            if _workbook_energy_date(cached, candidate) != realtime_date:
                continue
            return cached, candidate
        try:
            workbook = load_comparison_workbook(candidate)
        except Exception:
            continue
        if _workbook_energy_date(workbook, candidate) != realtime_date:
            continue
        # Missing price inputs must not discard independently valid market
        # data, such as this date's must-run capacity. Each metric validates
        # its own inputs after the dated workbook has been selected.
        return workbook, candidate
    return None, None


@lru_cache(maxsize=4096)
def _parse_date_text(text: str) -> date | None:
    # Pure str -> date memoisation: the three strptime attempts, their order
    # and their return value are unchanged. No workbook state is cached, so a
    # hit can never be stale across files; 287aae3's date-reading paths keep
    # their read-only/full-parser behaviour unchanged.
    for pattern in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            pass
    return None


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return _parse_date_text(value.strip())
    return None


def _date_label(value: date) -> str:
    weekdays = "一二三四五六日"
    return f"{value.month}月{value.day}日（周{weekdays[value.weekday()]}）"


def _section_text(
    sheet: Any,
    marker: str | tuple[str, ...],
    preferred_coordinate: str,
) -> str:
    markers = (marker,) if isinstance(marker, str) else marker
    preferred = str(sheet[preferred_coordinate].value or "")
    if any(item in preferred for item in markers):
        return preferred
    for row in range(1, min(int(sheet.max_row or 1), 200) + 1):
        value = sheet.cell(row, 1).value
        if isinstance(value, str) and any(item in value for item in markers):
            return value
    return preferred


def _dated_day_narrative(
    workbook: Any, report_date: date, *, sheet_name: str | None = None
) -> str | None:
    if sheet_name is not None and sheet_name not in workbook.sheetnames:
        return None
    sheets = workbook.worksheets if sheet_name is None else [workbook[sheet_name]]
    # 同日的实时副本可能保留旧简析。优先取“快报”，其他副本沿用后表、后行优先。
    sheets = sorted(sheets, key=lambda sheet: sheet.title.strip() == FALLBACK_SHEET_PREFIX)
    for sheet in reversed(sheets):
        if not sheet.title.strip().startswith(FALLBACK_SHEET_PREFIX):
            continue
        for row in range(min(int(sheet.max_row or 1), 200), 0, -1):
            value = sheet.cell(row, 1).value
            if not isinstance(value, str) or not _is_day_narrative(value):
                continue
            nearby_dates = [
                _as_date(sheet.cell(candidate_row, 1).value)
                for candidate_row in range(max(1, row - 2), min(int(sheet.max_row or row), row + 2) + 1)
                if candidate_row != row
            ]
            if report_date in nearby_dates:
                return value
    return None


def _recap_sheet_date_matches(sheet: Any, report_date: date) -> bool:
    """Whether the recap sheet's own dates can belong to the comparison date.

    备用简析没有单独的日期字段，只能看工作表里的日期。没有日期、日期命中目标日，
    或日期比目标日更新（快报按次日生成）时不阻拦；日期全部早于目标日说明这份
    快报并非当日，宁可按缺值处理。
    """

    known = {
        value
        for value in (
            _as_date(sheet.cell(row, 1).value)
            for row in range(1, min(int(sheet.max_row or 1), 200) + 1)
        )
        if value is not None
    }
    return not known or report_date in known or max(known) > report_date


def _date_matched_day_narrative(workbook: Any, report_date: date, fallback_sheet: Any) -> str:
    matched = _dated_day_narrative(workbook, report_date)
    if matched:
        return matched
    if not _recap_sheet_date_matches(fallback_sheet, report_date):
        return ""
    return _section_text(fallback_sheet, DAY_NARRATIVE_MARKERS, "A4")


def _date_matched_realtime_narrative(
    workbook: Any,
    realtime_date: date,
    fallback_sheet: Any,
) -> str:
    candidates: list[tuple[int, int, int, str]] = []
    for sheet_index, sheet in enumerate(workbook.worksheets):
        if not sheet.title.strip().startswith(FALLBACK_SHEET_PREFIX):
            continue
        for row in range(1, min(int(sheet.max_row or 1), 200) + 1):
            value = sheet.cell(row, 1).value
            if not isinstance(value, str) or (
                "实时简析" not in value and "实时市场简析" not in value
            ):
                continue
            nearby_dates = [
                _as_date(sheet.cell(candidate_row, 1).value)
                for candidate_row in range(
                    max(1, row - 3),
                    min(int(sheet.max_row or row), row + 3) + 1,
                )
                if candidate_row != row
            ]
            if realtime_date not in nearby_dates:
                continue
            fresh_price_marker = int(
                "全天实时均价" in value or "全省实时均价" in value
            )
            candidates.append((fresh_price_marker, sheet_index, row, value))
    if candidates:
        return max(candidates, key=lambda item: item[:3])[3]
    return _section_text(fallback_sheet, "实时市场简析", "A68")


def _date_matched_company_summary(workbook: Any, report_date: date, fallback: str) -> str:
    if "分公司" not in workbook.sheetnames:
        return fallback
    sheet = workbook["分公司"]
    if _as_date(sheet["A2"].value) != report_date:
        return fallback
    for row in range(1, min(int(sheet.max_row or 1), 80) + 1):
        label = _normalized_label(sheet.cell(row, 1).value)
        if "整体出清情况" not in label:
            continue
        text = "\n".join(
            str(sheet.cell(row, column).value or "")
            for column in range(1, min(int(sheet.max_column or 1), 24) + 1)
        ).strip()
        if "日前：" in text:
            return text
    return fallback


def _display_value(value: Any, number_format: str = "General") -> str:
    if value is None or isinstance(value, MergedCell):
        return ""
    if _is_excel_error(value):
        return "—"
    if isinstance(value, (datetime, date)):
        for marker, title in _DISPLAY_TITLE_FORMATS.items():
            if marker in number_format:
                return f"{title}（{value.year}/{value.month}/{value.day}）"
        return f"{value.month}月{value.day}日"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if abs(value) >= 1_000_000_000_000:
            return "—"
        percent_decimals, placeholder, custom_format = _number_format_info(number_format)
        if "%" in number_format:
            return f"{float(value) * 100:.{percent_decimals}f}%"
        if abs(value) < 1e-10:
            return "0"
        if placeholder and custom_format:
            decimal_pattern = placeholder.group(2) or ""
            decimals = len(decimal_pattern)
            rounded = Decimal(str(value)).quantize(
                Decimal(1).scaleb(-decimals),
                rounding=ROUND_HALF_UP,
            )
            if rounded == 0:
                rounded = abs(rounded)
            use_grouping = "," in placeholder.group(1)
            text = f"{rounded:,.{decimals}f}" if use_grouping else f"{rounded:.{decimals}f}"
            optional_decimals = len(decimal_pattern) - len(decimal_pattern.rstrip("#"))
            if optional_decimals and "." in text:
                integer, fraction = text.split(".", 1)
                required = decimals - optional_decimals
                fraction = fraction.rstrip("0")
                if len(fraction) < required:
                    fraction = fraction.ljust(required, "0")
                text = f"{integer}.{fraction}" if fraction else integer
            return text
        if float(value).is_integer():
            return f"{int(value)}"
        return f"{value:.2f}".rstrip("0").rstrip(".")
    return str(value)


def _theme_colors(workbook: Any) -> list[str]:
    if not workbook.loaded_theme:
        return []
    try:
        root = ElementTree.fromstring(workbook.loaded_theme)
    except (ElementTree.ParseError, TypeError):
        return []
    scheme = next((item for item in root.iter() if item.tag.endswith("}clrScheme")), None)
    if scheme is None:
        return []
    colors_by_name: dict[str, str] = {}
    for entry in scheme:
        color = next(iter(entry), None)
        name = entry.tag.rsplit("}", 1)[-1]
        raw = "000000" if color is None else color.attrib.get("lastClr") or color.attrib.get("val") or "000000"
        colors_by_name[name] = raw[-6:].upper()
    # Excel's theme index order is bg1, tx1, bg2, tx2, accents, links;
    # clrScheme stores the first four as dk1, lt1, dk2, lt2.
    index_order = (
        "lt1",
        "dk1",
        "lt2",
        "dk2",
        "accent1",
        "accent2",
        "accent3",
        "accent4",
        "accent5",
        "accent6",
        "hlink",
        "folHlink",
    )
    return [colors_by_name.get(name, "000000") for name in index_order]


def _apply_tint(rgb: str, tint: float) -> str:
    if not tint:
        return rgb.upper()
    red, green, blue = (int(rgb[index : index + 2], 16) / 255 for index in (0, 2, 4))
    hue, lightness, saturation = rgb_to_hls(red, green, blue)
    if tint < 0:
        lightness *= 1 + tint
    else:
        lightness = lightness * (1 - tint) + tint
    tinted = hls_to_rgb(hue, max(0, min(1, lightness)), saturation)
    return "".join(f"{round(channel * 255):02X}" for channel in tinted)


def _rgb(value: Any, theme_colors: list[str], *, auto: str | None = None) -> str | None:
    if value is None:
        return None
    color_type = getattr(value, "type", None)
    rgb = ""
    if color_type == "rgb":
        rgb = str(getattr(value, "rgb", ""))
    elif color_type == "theme":
        theme = getattr(value, "theme", None)
        if isinstance(theme, int) and 0 <= theme < len(theme_colors):
            rgb = theme_colors[theme]
    elif color_type == "indexed":
        indexed = getattr(value, "indexed", None)
        if isinstance(indexed, int) and 0 <= indexed < len(COLOR_INDEX):
            rgb = COLOR_INDEX[indexed]
    elif color_type == "auto" or getattr(value, "auto", False):
        return auto
    if len(rgb) == 8:
        rgb = rgb[2:]
    if len(rgb) == 6:
        tint = float(getattr(value, "tint", 0) or 0)
        return f"#{_apply_tint(rgb, tint)}"
    return None


def _border_rule(
    side: Any, edge: str, theme_colors: list[str], cache: dict | None = None
) -> str | None:
    style = getattr(side, "style", None)
    if not style:
        return None
    color_obj = getattr(side, "color", None)
    color = _rgb(color_obj, theme_colors, auto="#000000") or "#000000"
    tint = float(getattr(color_obj, "tint", 0) or 0)
    key = (style, color, tint)
    if cache is None:
        cache = {}
    decoration = cache.get(key)
    if decoration is None:
        width = "1px"
        line_style = "solid"
        if style in {"medium", "mediumDashed", "mediumDashDot", "mediumDashDotDot"}:
            width = "2px"
        elif style == "thick":
            width = "3px"
        elif style == "double":
            width, line_style = "3px", "double"
        elif style in {"dashed", "dashDot", "dashDotDot", "slantDashDot"}:
            line_style = "dashed"
        elif style in {"dotted", "hair"}:
            line_style = "dotted"
        decoration = f"{width} {line_style} {color}"
        cache[key] = decoration
    return f"border-{edge}:{decoration}"


_CELL_VALUE = object()


def _cell_style(
    cell: Any, theme_colors: list[str], border_cache: dict | None = None, *, value: Any = _CELL_VALUE
) -> str:
    if border_cache is None:
        border_cache = {}
    rules: list[str] = []
    fill = None
    if getattr(cell.fill, "fill_type", None) == "solid":
        fill = _rgb(getattr(cell.fill, "fgColor", None), theme_colors)
    font_color = _rgb(getattr(cell.font, "color", None), theme_colors, auto="#000000")
    if fill:
        rules.append(f"background-color:{fill}")
    if font_color:
        rules.append(f"color:{font_color}")
    if cell.font.name:
        family = str(cell.font.name).replace("'", "\\'")
        rules.append(f"font-family:'{family}','PingFang SC','Microsoft YaHei',sans-serif")
    if cell.font.sz:
        source_size = float(cell.font.sz)
        screen_size = max(9, min(16, source_size * 2 / 3))
        print_size = max(1.9, min(4.6, source_size * 4.6 / 24))
        rules.append(f"--excel-font-size:{screen_size:.2f}px")
        rules.append(f"--excel-print-font-size:{print_size:.2f}pt")
    if cell.font.bold:
        rules.append("font-weight:700")
    if cell.font.italic:
        rules.append("font-style:italic")
    decorations = []
    if cell.font.underline:
        decorations.append("underline")
    if cell.font.strike:
        decorations.append("line-through")
    if decorations:
        rules.append(f"text-decoration:{' '.join(decorations)}")
    horizontal = {
        "left": "left",
        "center": "center",
        "right": "right",
        "justify": "justify",
        "centerContinuous": "center",
        "distributed": "justify",
    }.get(cell.alignment.horizontal)
    if horizontal:
        rules.append(f"text-align:{horizontal}")
    if cell.alignment.vertical in {"top", "center", "bottom"}:
        vertical = "middle" if cell.alignment.vertical == "center" else cell.alignment.vertical
        rules.append(f"vertical-align:{vertical}")
    if cell.alignment.wrap_text:
        rules.append("white-space:normal")
    if cell.alignment.indent:
        edge = "right" if horizontal == "right" else "left"
        rules.append(f"padding-{edge}:{3 + int(cell.alignment.indent) * 9}px")
    for edge in ("left", "right", "top", "bottom"):
        rule = _border_rule(getattr(cell.border, edge), edge, theme_colors, border_cache)
        if rule:
            rules.append(rule)
    if value is _CELL_VALUE:
        value = cell.value
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and value < 0
        and "[red]" in str(cell.number_format).lower()
    ):
        rules.append("color:#FF0000")
    return ";".join(rules)


def _table_model(
    sheet: Any, cell_range: str, theme_colors: list[str], *, visible_only: bool = False
) -> dict[str, Any]:
    min_col, min_row, max_col, max_row = range_boundaries(cell_range)
    visible_rows = [row for row in range(min_row, max_row + 1) if not sheet.row_dimensions[row].hidden]
    hidden_columns = {
        column
        for dimension in sheet.column_dimensions.values()
        if visible_only and dimension.hidden
        for first in (dimension.min or column_index_from_string(dimension.index),)
        for column in range(first, (dimension.max or first) + 1)
    }
    columns = [column for column in range(min_col, max_col + 1) if column not in hidden_columns]
    merge_by_anchor: dict[tuple[int, int], tuple[int, int, int, int]] = {}
    merged_children: set[tuple[int, int]] = set()
    for merged in sheet.merged_cells.ranges:
        if (
            merged.min_row >= min_row
            and merged.max_row <= max_row
            and merged.min_col >= min_col
            and merged.max_col <= max_col
        ):
            merge_rows = [
                row for row in range(merged.min_row, merged.max_row + 1)
                if not visible_only or row in visible_rows
            ]
            merge_columns = [
                column for column in range(merged.min_col, merged.max_col + 1)
                if column not in hidden_columns
            ]
            if not merge_rows or not merge_columns:
                continue
            anchor = (merge_rows[0], merge_columns[0])
            merge_by_anchor[anchor] = (merged.min_row, merged.min_col, len(merge_rows), len(merge_columns))
            merged_children.update(
                (row, column) for row in merge_rows for column in merge_columns
                if (row, column) != anchor
            )

    rows: list[dict[str, Any]] = []
    # Cache is scoped to this single table parse, so it never leaks across
    # workbooks (theme_colors is constant within one _table_model call).
    border_cache: dict = {}
    for row in visible_rows:
        cells: list[dict[str, Any]] = []
        for column in columns:
            if (row, column) in merged_children:
                continue
            source_row, source_column, rowspan, colspan = merge_by_anchor.get((row, column), (row, column, 1, 1))
            cell = sheet.cell(source_row, source_column)
            cells.append(
                {
                    "value": _display_value(cell.value, cell.number_format),
                    "rowspan": rowspan,
                    "colspan": colspan,
                    "style": _cell_style(cell, theme_colors, border_cache),
                }
            )
        height = sheet.row_dimensions[row].height
        rows.append({"cells": cells, "height": round(float(height), 1) if height else None})

    widths = []
    for column in columns:
        width = sheet.column_dimensions[get_column_letter(column)].width or 9
        widths.append(max(64, min(210, round(float(width) * 7 + 10))))
    return {
        "range": cell_range,
        "rows": rows,
        "column_widths": widths,
        "min_width": sum(widths),
    }


def _workbook_source(path: str | Path, label: str = "出清情况 Excel") -> Path:
    source = Path(path).expanduser().resolve()
    if source.suffix.lower() != ".xlsx" or not source.is_file():
        raise ValueError(f"{label} 不存在或格式不正确：{source}")
    return source


@reuse_workbook_inputs
def validate_report_workbook(path: str | Path) -> Path:
    source = _workbook_source(path)
    workbook = load_workbook(source, data_only=True, read_only=False)
    _select_report_sheet(workbook)
    return source


def _day_sheet_date(sheet: Any) -> date | None:
    for coordinate in ("A6", "A2", "A7"):
        detected = _as_date(sheet[coordinate].value)
        if detected:
            return detected
    return None


def _report_date_from_sheet(sheet: Any, source: Path) -> date:
    """A6 -> A2 -> A7 -> filename, shared by every date-reading path."""
    detected = _day_sheet_date(sheet)
    if detected:
        return detected
    if filename_date := _filename_report_date(source):
        return filename_date
    raise ValueError("无法从“新快报”工作表识别报告日期。")


def _filename_report_date(source: Path) -> date | None:
    match = WORKBOOK_DATE_RE.search(source.name)
    if match:
        try:
            return date(int(match["year"]), int(match["month"]), int(match["day"]))
        except ValueError:
            return None
    return None


def _workbook_date_warnings(source: Path, report_date: date, sheet_name: str) -> list[str]:
    filename_date = _filename_report_date(source)
    if filename_date is not None and filename_date != report_date:
        return [f"出清情况 Excel 文件名日期为 {filename_date}，采用“{sheet_name}”工作表日期 {report_date}。"]
    return []


@reuse_workbook_inputs
def infer_report_date(path: str | Path) -> date:
    """Read only the date cells, never the full-day clearing tables.

    The D-day full-day clearing tables made the input workbook much larger.
    ``read_only=False`` builds every cell, style, chart and merged range of
    those tables just to read A6/A2/A7, which cost seconds per call and, being
    pure Python, starved the Tk main loop while the toolbox read the date on a
    worker thread.

    The streaming handle is now used for every sheet the fast selector
    understands: ``新快报`` and the ``新`` alias that current workbooks carry.
    The selector previously accepted only ``新快报``, so current workbooks - the
    ones with the D-day clearing tables - always fell back to the full parse.
    Callers that already hold the full workbook (CLI validation, pipeline)
    reuse it instead of opening a second handle. Legacy workbooks without a
    recognisable alias still go through the full parser, whose sheet selection
    depends on merged headers and must keep its original behaviour and error
    messages.
    """
    source = _workbook_source(path)
    caller_workbook = cached_workbook(source, data_only=True, read_only=False)
    if caller_workbook is not None:
        return _report_date_from_sheet(_select_report_sheet(caller_workbook), source)

    try:
        light = cached_workbook(source, data_only=True, read_only=True)
        owned_light = light is None
        if owned_light:
            light = load_workbook(source, data_only=True, read_only=True)
        try:
            light_sheet = _select_report_sheet_light(light)
            if light_sheet is not None:
                return _report_date_from_sheet(light_sheet, source)
        finally:
            # 调用方作用域里的句柄由 reuse_workbook_inputs 统一关闭，避免提前关闭后复用。
            if owned_light:
                light.close()
    except ValueError:
        raise  # 真实的日期/工作表错误保持原口径，不静默回退
    except Exception:
        pass  # 只读通道不兼容时回退完整解析

    workbook = load_workbook(source, data_only=True, read_only=False)
    return _report_date_from_sheet(_select_report_sheet(workbook), source)


@reuse_workbook_inputs
def validate_day_ahead_comparison_workbook(path: str | Path) -> Path:
    """Validate the D workbook used for company day-ahead comparisons.

    Older clearing workbooks do not always contain the narrative quick-report
    sheet, so the stable ``分公司`` worksheet is the contract for this input.
    """

    source = _workbook_source(path, "D 日前对比表")
    workbook = load_comparison_workbook(source)
    if "分公司" not in workbook.sheetnames:
        raise ValueError("D 日前对比表缺少“分公司”工作表。")
    return source


@reuse_workbook_inputs
def infer_day_ahead_comparison_date(path: str | Path) -> date:
    source = _workbook_source(path, "D 日前对比表")
    workbook = load_comparison_workbook(source)
    if "分公司" not in workbook.sheetnames:
        raise ValueError("D 日前对比表缺少“分公司”工作表。")
    if ENERGY_METRICS_SHEET_NAME in workbook.sheetnames:
        sheet = workbook[ENERGY_METRICS_SHEET_NAME]
        if _is_new_report_layout(sheet):
            return _report_date_from_sheet(sheet, source)
    candidates = [
        ("分公司", "A2"),
        ("日报", "A1"),
        ("日前", "A1"),
        ("快报 ", "G2"),
        ("快报  (日前)", "G2"),
    ]
    for sheet_name, coordinate in candidates:
        if sheet_name in workbook.sheetnames:
            detected = _as_date(workbook[sheet_name][coordinate].value)
            if detected:
                return detected
    match = WORKBOOK_DATE_RE.search(source.name)
    if match:
        return date(int(match["year"]), int(match["month"]), int(match["day"]))
    raise ValueError("无法从 D 日前对比表识别日期。")


def _normalized_label(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or ""))


def _find_header_column(sheet: Any, marker: str, *, max_row: int = 12, max_column: int = 24) -> int | None:
    target = _normalized_label(marker)
    for row in range(1, min(int(sheet.max_row or max_row), max_row) + 1):
        for column in range(1, min(int(sheet.max_column or max_column), max_column) + 1):
            if target in _normalized_label(sheet.cell(row, column).value):
                return column
    return None


def _find_company_summary_row(sheet: Any) -> int | None:
    timelines = sheet_timeline_cache()
    if timelines and sheet in timelines and backend_mode() != "python" and "day_summary" in timelines[sheet]:
        return timelines[sheet]["day_summary"]
    for row in range(1, min(int(sheet.max_row or 1), 80) + 1):
        label = _normalized_label(sheet.cell(row, 1).value)
        if label == "新能源":
            return None
        if label in {"分公司火电", "分公司", "火电机组合计"}:
            return row
    return None


def _merged_anchor_map(sheet: Any) -> dict[tuple[int, int], tuple[int, int]]:
    """Per-sheet (row, col) -> merge anchor lookup, built once per sheet object.

    Cached on the sheet itself so it is isolated per worksheet and is never
    reused across files; the parser only ever reads merged ranges, so the map
    cannot go stale within one parse.
    """
    cached = getattr(sheet, "_gd_merged_anchor_map", None)
    if cached is None:
        anchors: dict[tuple[int, int], tuple[int, int]] = {}
        native_merges = getattr(sheet, "_merges", None)
        if native_merges is not None:
            for min_col, min_row, max_col, max_row in native_merges:
                anchor = (min_row, min_col)
                for row in range(min_row, max_row + 1):
                    for column in range(min_col, max_col + 1):
                        if (row, column) != anchor and (row, column) not in anchors:
                            anchors[(row, column)] = anchor
        else:
            for merged in sheet.merged_cells.ranges:
                anchor = (merged.min_row, merged.min_col)
                for row in range(merged.min_row, merged.max_row + 1):
                    for column in range(merged.min_col, merged.max_col + 1):
                        # Keep the first range for a coordinate, matching the
                        # original linear scan's first-match behaviour.
                        if (row, column) != anchor and (row, column) not in anchors:
                            anchors[(row, column)] = anchor
        sheet._gd_merged_anchor_map = anchors
        cached = anchors
    return cached


def _merged_header_value(sheet: Any, row: int, column: int) -> Any:
    """Return a header value, including the anchor of a merged header cell."""

    if getattr(sheet, "_merges", None) is not None:
        anchor = _merged_anchor_map(sheet).get((row, column))
        if anchor is not None:
            return sheet.cell(anchor[0], anchor[1]).value
        return sheet.cell(row, column).value
    cell = sheet.cell(row, column)
    if not isinstance(cell, MergedCell):
        return cell.value
    anchor = _merged_anchor_map(sheet).get((row, column))
    if anchor is not None:
        return sheet.cell(anchor[0], anchor[1]).value
    return cell.value


def _find_header_column_by_hierarchy(
    sheet: Any,
    parent: str,
    children: tuple[str, ...],
    *,
    before_row: int,
    after_row: int = 2,
    exact_parent: bool = False,
) -> int | None:
    """Find a metric column from its merged parent and child header labels."""

    parent_label = _normalized_label(parent)
    child_labels = {_normalized_label(child) for child in children}
    max_column = min(int(sheet.max_column or 1), 80)
    max_row = min(max(before_row - 1, 1), int(sheet.max_row or 1))
    for row in range(max(2, after_row), max_row + 1):
        for column in range(1, max_column + 1):
            child = _normalized_label(sheet.cell(row, column).value)
            if child not in child_labels:
                continue
            for parent_row in range(row - 1, max(0, row - 4), -1):
                header = _normalized_label(_merged_header_value(sheet, parent_row, column))
                matches_parent = header == parent_label if exact_parent else parent_label in header
                if matches_parent:
                    return column
    return None


def _header_column_lookup(sheet: Any, before_row: int, after_row: int = 2):
    """Scan the header grid once and expose a memoised column lookup.

    Reproduces _find_header_column_by_hierarchy (820-830) exactly: rows in
    ascending order, columns in ascending order, and the 3-row parent lookback
    ``range(row - 1, max(0, row - 4), -1)`` with the exact/substring match.
    A query that finds no column falls back to the original function.
    """
    max_column = min(int(sheet.max_column or 1), 80)
    max_row = min(max(before_row - 1, 1), int(sheet.max_row or 1))
    scan: dict[tuple[int, int], tuple[str, list[str]]] = {}
    for row in range(1, max_row + 1):
        for column in range(1, max_column + 1):
            headers = [
                _normalized_label(_merged_header_value(sheet, parent_row, column))
                for parent_row in range(row - 1, max(0, row - 4), -1)
            ]
            scan[(row, column)] = (
                _normalized_label(sheet.cell(row, column).value),
                headers,
            )
    cache: dict[tuple[str, tuple[str, ...], bool], int | None] = {}

    def lookup(parent: str, children: tuple[str, ...], exact_parent: bool) -> int | None:
        key = (parent, children, exact_parent)
        if key in cache:
            return cache[key]
        parent_label = _normalized_label(parent)
        child_labels = {_normalized_label(child) for child in children}
        column = None
        for row in range(max(2, after_row), max_row + 1):
            for candidate in range(1, max_column + 1):
                child, headers = scan[(row, candidate)]
                if child not in child_labels:
                    continue
                for header in headers:
                    matches = header == parent_label if exact_parent else parent_label in header
                    if matches:
                        column = candidate
                        break
                if column is not None:
                    break
            if column is not None:
                break
        if column is None:
            column = _find_header_column_by_hierarchy(
                sheet, parent, children,
                before_row=before_row, after_row=after_row, exact_parent=exact_parent,
            )
        cache[key] = column
        return column

    return lookup


def _find_standalone_header_column(
    sheet: Any,
    label: str,
    *,
    before_row: int,
    lookback: int = 3,
    standalone_only: bool = False,
) -> int | None:
    """Find a non-hierarchical header immediately above a recap row."""

    target = _normalized_label(label)
    max_column = min(int(sheet.max_column or 1), 80)
    for row in range(max(1, before_row - lookback), before_row):
        for column in range(1, max_column + 1):
            if _normalized_label(_merged_header_value(sheet, row, column)) == target:
                if standalone_only and row > 1:
                    above = _merged_header_value(sheet, row - 1, column)
                    if (
                        above not in (None, "")
                        and not _normalized_label(above).startswith("单位")
                        and _as_date(above) is None
                    ):
                        continue
                return column
    return None


_RECAP_HEADERS = {
    "energy": ("日前出清", ("电量",), False),
    "price": ("日前出清", ("电价",), False),
    "deviation": ("日前偏差", ("电量",), False),
    "price_energy": ("日前出清", ("电量",), True),
    "electricity_fee": ("当日合计", ("电能电费", "电能量电费"), True),
    "capacity_fee": ("当日合计", ("容量电费",), True),
    "margin": ("日前偏差", ("边际贡献",), False),
    "long_term_energy": ("中长期", ("电量",), True),
    "long_term_margin": ("中长期", ("边际贡献", "边际收益"), True),
}


def _recap_label(cell):
    if isinstance(cell, MergedCell):
        return None
    value = cell.value
    if value in (None, "") or isinstance(value, date):
        return ""
    if isinstance(value, str) and value.strip()[:1].isdigit() and _as_date(value) is not None:
        return ""
    # A nonempty parent containing only spaces, False or 0 still blocks a standalone fee.
    return _normalized_label(value) or " "


def _recap_grid(sheet, start, stop, width):
    """Bounded, zero-based snapshot. stop is the first excluded worksheet row."""
    native_merges = getattr(sheet, "_merges", None)
    anchors = _merged_anchor_map(sheet) if native_merges is not None else None
    grid = [
        [
            None if anchors is not None and (row_idx, col_idx) in anchors else _recap_label(c)
            for col_idx, c in enumerate(row, 1)
        ]
        for row_idx, row in enumerate(
            sheet.iter_rows(min_row=start, max_row=stop - 1, min_col=1, max_col=width),
            start,
        )
    ] if stop > start else []
    ranges = []
    if native_merges is not None:
        for min_col, min_row, max_col, max_row in native_merges:
            if min_row >= stop or max_row < start or min_col > width:
                continue
            if min_row < start:
                anchor = _recap_label(sheet.cell(min_row, min_col))
                grid[0][min_col - 1] = anchor
            ranges.append((max(0, min_row - start), min_col - 1,
                           max_row - start, max_col - 1))
    else:
        for merged in sheet.merged_cells.ranges:
            if merged.min_row >= stop or merged.max_row < start or merged.min_col > width:
                continue
            if merged.min_row < start:
                # The original anchor can precede the three-row hierarchy lookback.
                anchor = _recap_label(sheet.cell(merged.min_row, merged.min_col))
                grid[0][merged.min_col - 1] = anchor
            ranges.append((max(0, merged.min_row - start), merged.min_col - 1,
                           merged.max_row - start, merged.max_col - 1))
    return {"grid": grid, "ranges": ranges}


def _recap_values(sheet, row, width):
    values = []
    for col in range(1, width + 1):
        value = _number(sheet.cell(row, col).value)
        # Nonfinite text remains distinguishable from missing data on non-fee columns.
        values.append(str(value) if value is not None and not isfinite(value) else value)
    return values


def _native_day_metrics(sheet, summary_row):
    mode = backend_mode()
    if mode == "python":
        return None
    width = min(int(sheet.max_column or 1), 80)
    if mode == "auto" and width * (summary_row - 1) < (150 if native_session_ready() else 5_000):
        return None
    metrics = invoke("market_payload", "day_metrics", {
        **_recap_grid(sheet, 1, summary_row, width),
        "queries": _RECAP_HEADERS, "values": _recap_values(sheet, summary_row, width),
    })
    if metrics is not None:
        return {key: _number(value) for key, value in metrics.items()}
    return None


def _day_ahead_summary_metrics(sheet: Any) -> dict[str, Any]:
    """Read company day-ahead KPIs from labelled recap headers, not offsets."""

    summary_row = _find_company_summary_row(sheet)
    if summary_row is None:
        return {
            "energy": None,
            "price": None,
            "long_term_energy_price": None,
            "capacity_energy_price": None,
            "electricity_fee": None,
            "capacity_fee": None,
            "deviation": None,
            "margin": None,
            "long_term_energy": None,
            "long_term_margin": None,
            "day_total_energy_price": None,
            "day_total_capacity_price": None,
        }

    # One header scan serves every KPI lookup instead of ~11 full rescan passes.
    metrics = _native_day_metrics(sheet, summary_row)
    if metrics is not None:
        return metrics
    lookup = _header_column_lookup(sheet, summary_row)
    columns = {key: lookup(*query) for key, query in _RECAP_HEADERS.items()}

    def value(key: str, *, meaningful: bool = False) -> float | None:
        column = columns[key]
        if column is None:
            return None
        parser = _meaningful_number if meaningful else _number
        number = parser(sheet.cell(summary_row, column).value)
        if _RECAP_HEADERS[key][2] and number is not None and not isfinite(number):
            return None
        return number

    energy = value("energy", meaningful=True)
    energy_price = value("price", meaningful=True)
    deviation_energy = value("deviation")
    # All day-ahead price entry points use these fees and this recap row's
    # clearing energy. Explicit price caches and legacy quantity/price models
    # cannot substitute for a missing input.
    price_energy = value("price_energy")
    if price_energy == 0:
        price_energy = None
    electricity_fee = value("electricity_fee")
    capacity_total_column = columns["capacity_fee"]
    capacity_fee = value("capacity_fee")
    if capacity_total_column is None:
        standalone_capacity_column = _find_standalone_header_column(
            sheet, "容量电费", before_row=summary_row,
            lookback=summary_row - 1, standalone_only=True,
        )
        if standalone_capacity_column is not None:
            capacity_fee = _number(sheet.cell(summary_row, standalone_capacity_column).value)
            if capacity_fee is not None and not isfinite(capacity_fee):
                capacity_fee = None
    long_term_energy_price = (
        electricity_fee / price_energy * 1000
        if price_energy is not None and electricity_fee is not None else None
    )
    capacity_energy_price = (
        (electricity_fee + capacity_fee) / price_energy * 1000
        if price_energy is not None and electricity_fee is not None and capacity_fee is not None
        else None
    )
    if long_term_energy_price is not None and not isfinite(long_term_energy_price):
        long_term_energy_price = None
    if capacity_energy_price is not None and not isfinite(capacity_energy_price):
        capacity_energy_price = None

    return {
        "energy": energy,
        "price": energy_price,
        "long_term_energy_price": long_term_energy_price,
        "capacity_energy_price": capacity_energy_price,
        "electricity_fee": electricity_fee,
        "capacity_fee": capacity_fee,
        "deviation": deviation_energy,
        "margin": value("margin"),
        "long_term_energy": value("long_term_energy"),
        "long_term_margin": value("long_term_margin"),
        "day_total_energy_price": long_term_energy_price,
        "day_total_capacity_price": capacity_energy_price,
    }


def _day_ahead_price_card(
    label: str, value: float | None, metrics: dict[str, Any], comparison_key: str
) -> dict[str, Any]:
    card = _card(label, value, "元/兆瓦时")
    card["price_basis"] = "day_fee"
    comparison_value = metrics[comparison_key]
    card["day_total_value"] = (
        comparison_value
        if comparison_value is not None and isfinite(comparison_value)
        else None
    )
    return card


def _company_day_ahead_text(sheet: Any) -> str:
    for row in range(1, min(int(sheet.max_row or 1), 80) + 1):
        if "整体出清情况" not in _normalized_label(sheet.cell(row, 1).value):
            continue
        text = "\n".join(
            str(sheet.cell(row, column).value or "")
            for column in range(1, min(int(sheet.max_column or 1), 24) + 1)
        )
        return text.split("实时：", 1)[0]
    return ""


def _legacy_quick_report_profit(workbook: Any) -> float | None:
    """Read thermal plus renewable company profit from legacy quick reports."""

    for sheet in reversed(workbook.worksheets):
        if not sheet.title.strip().startswith(FALLBACK_SHEET_PREFIX):
            continue
        profit_columns: list[int] = []
        company_rows: list[int] = []
        for row in range(1, min(int(sheet.max_row or 1), 30) + 1):
            if _normalized_label(sheet.cell(row, 1).value) == "分公司":
                company_rows.append(row)
            for column in range(1, min(int(sheet.max_column or 1), 60) + 1):
                if _normalized_label(sheet.cell(row, column).value) == "盈亏":
                    profit_columns.append(column)
        for column in reversed(sorted(set(profit_columns))):
            values = [
                value
                for row in company_rows
                if (value := _number(sheet.cell(row, column).value)) is not None
            ]
            if values:
                return sum(values)
    return None


def _day_ahead_company_profit(sheet: Any) -> float | None:
    """Return thermal plus renewable profit from the day-ahead recap."""

    if _is_new_report_layout(sheet):
        thermal = _number(sheet["U8"].value)
        renewable = _number(sheet["U32"].value)
        return thermal + renewable if thermal is not None and renewable is not None else None
    day_range, _ = _appendix_ranges(sheet)
    _, start, _, end = range_boundaries(day_range)
    renewable_marker = next(
        (
            row
            for row in range(start, end + 1)
            if _normalized_label(sheet.cell(row, 1).value) == "新能源"
        ),
        None,
    )
    thermal_end = renewable_marker - 1 if renewable_marker is not None else end
    thermal_row = next(
        (
            row
            for row in range(start, thermal_end + 1)
            if _normalized_label(sheet.cell(row, 1).value) == "分公司"
        ),
        None,
    )
    thermal = _number(sheet.cell(thermal_row, 17).value) if thermal_row else None
    if renewable_marker is None:
        return thermal
    renewable_row = next(
        (
            row
            for row in range(renewable_marker + 1, end + 1)
            if _normalized_label(sheet.cell(row, 1).value) == "分公司"
        ),
        None,
    )
    renewable = _number(sheet.cell(renewable_row, 17).value) if renewable_row else None
    if thermal is None or renewable is None:
        return None
    return thermal + renewable


def _realtime_company_profit(sheet: Any, thermal_row: int) -> float | None:
    """Return thermal plus renewable profit from the realtime recap."""

    _, realtime_range = _appendix_ranges(sheet)
    _, start, _, end = range_boundaries(realtime_range)
    profit_column = 19 if _is_new_report_layout(sheet) else 15
    thermal = _number(sheet.cell(thermal_row, profit_column).value)
    renewable_row = next(
        (
            row
            for row in range(start, end + 1)
            if _normalized_label(sheet.cell(row, 1).value) == "分公司新能源"
        ),
        None,
    )
    if renewable_row is None:
        return thermal
    renewable = _number(sheet.cell(renewable_row, profit_column).value)
    if thermal is None or renewable is None:
        return None
    return thermal + renewable


def _comparison_day_ahead_profit(workbook: Any) -> float | None:
    if ENERGY_METRICS_SHEET_NAME in workbook.sheetnames:
        sheet = workbook[ENERGY_METRICS_SHEET_NAME]
        if _is_new_report_layout(sheet):
            return _day_ahead_company_profit(sheet)
    for name in (SHEET_NAME, *REPORT_SHEET_ALIASES):
        if name not in workbook.sheetnames:
            continue
        sheet = workbook[name]
        day_range, _ = _appendix_ranges(sheet)
        _, start, _, end = range_boundaries(day_range)
        has_renewable = any(
            _normalized_label(sheet.cell(row, 1).value) == "新能源"
            for row in range(start, end + 1)
        )
        value = _day_ahead_company_profit(sheet)
        if has_renewable or value is not None:
            return value
    return _legacy_quick_report_profit(workbook)


@with_native_session
@reuse_workbook_inputs
def parse_day_ahead_comparison_workbook(path: str | Path) -> dict[str, Any]:
    """Read D company day-ahead summary metrics for D+1 comparisons."""

    source = _workbook_source(path, "D 日前对比表")
    workbook = load_comparison_workbook(source)
    if "分公司" not in workbook.sheetnames:
        raise ValueError("D 日前对比表缺少“分公司”工作表。")
    sheet = workbook["分公司"]
    new_sheet = workbook[ENERGY_METRICS_SHEET_NAME] if ENERGY_METRICS_SHEET_NAME in workbook.sheetnames else None
    new_layout = new_sheet is not None and _is_new_report_layout(new_sheet)
    if new_layout:
        sheet = new_sheet
    summary_row = _find_company_summary_row(sheet)
    if summary_row is None:
        raise ValueError("D 日前对比表的“分公司”工作表缺少分公司汇总行。")

    recap_sheet = sheet if new_layout else next(
        (
            workbook[name]
            for name in (SHEET_NAME, *REPORT_SHEET_ALIASES)
            if name in workbook.sheetnames
            and _find_company_summary_row(workbook[name]) is not None
        ),
        sheet,
    )
    comparison_metrics = _day_ahead_summary_metrics(sheet)
    recap_metrics = comparison_metrics if recap_sheet is sheet else _day_ahead_summary_metrics(recap_sheet)
    energy = comparison_metrics["energy"] or recap_metrics["energy"]
    capacity_energy_price = recap_metrics["capacity_energy_price"]
    report_date = infer_day_ahead_comparison_date(source)
    warnings = _workbook_date_warnings(source, report_date, sheet.title)
    return {
        "report_date": report_date.isoformat(),
        "report_date_label": _date_label(report_date),
        "source_path": str(source),
        "warnings": warnings,
        "operations": _operations(workbook),
        "market_cards": [
            _market_average_price_card(
                _date_matched_day_narrative(workbook, report_date, recap_sheet)
            )
        ],
        "cards": [
            _card("日前出清电量", energy, "万千瓦时"),
            _card(
                "日前加权均价",
                comparison_metrics["price"] or recap_metrics["price"],
                "元/兆瓦时",
            ),
            _day_ahead_price_card(
                "含中长期电能电价",
                recap_metrics["long_term_energy_price"],
                recap_metrics,
                "day_total_energy_price",
            ),
            _day_ahead_price_card(
                "含容量综合电价", capacity_energy_price, recap_metrics, "day_total_capacity_price"
            ),
            _card(
                "较中长期偏差",
                comparison_metrics["deviation"] or recap_metrics["deviation"],
                "万千瓦时",
            ),
            _card("日前边际收益", recap_metrics["margin"], "万元"),
            _card("中长期电量", recap_metrics["long_term_energy"], "万千瓦时"),
            _card("中长期边际收益", recap_metrics["long_term_margin"], "万元"),
        ],
    }


def find_company_clearing_workbook(
    analysis_date: date,
    search_dir: str | Path | None = None,
) -> Path | None:
    directory = Path(search_dir) if search_dir else Path.home() / "Downloads"
    if not directory.is_dir():
        return None
    candidates = [
        path
        for path in directory.glob("*出清情况（分公司*.xlsx")
        if path.is_file() and not path.name.startswith("~$")
        and _filename_report_date(path) == analysis_date
    ]
    return max(candidates, key=lambda path: (path.stat().st_mtime, path.name)) if candidates else None


def find_previous_workbook(path: str | Path, report_date: date | None = None) -> Path | None:
    source = Path(path).resolve()
    target_date = report_date or infer_report_date(source)
    candidates: list[tuple[date, Path]] = []
    for candidate in source.parent.glob("*.xlsx"):
        if candidate == source or candidate.name.startswith("~$"):
            continue
        match = WORKBOOK_DATE_RE.search(candidate.name)
        if not match:
            continue
        candidate_date = date(int(match["year"]), int(match["month"]), int(match["day"]))
        if candidate_date < target_date:
            candidates.append((candidate_date, candidate))
    if not candidates:
        return None
    latest_date = max(item[0] for item in candidates)
    same_day = [item[1] for item in candidates if item[0] == latest_date]
    return max(same_day, key=lambda item: (item.stat().st_mtime, item.name))


def _operations(workbook: Any) -> dict[str, str]:
    if "基础信息" not in workbook.sheetnames:
        return {}
    sheet = workbook["基础信息"]
    limit = min(int(sheet.max_row or 1), 150)
    if backend_mode() == "rust":
        rows = [
            [str(cell.value or "").strip() for cell in row]
            for row in sheet.iter_rows(min_row=1, max_row=limit, min_col=1, max_col=3)
        ]
        result = invoke("market_payload", "report_operations", {"rows": rows})
        if result is not None:
            return result
    plant_names = {
        "汕头": "汕头厂",
        "汕头厂": "汕头厂",
        "海门": "海门厂",
        "海门厂": "海门厂",
        "东莞": "东莞厂",
        "东莞厂": "东莞厂",
        "清远": "清远厂",
        "清远厂": "清远厂",
    }
    groups: dict[str, list[tuple[str, str]]] = {plant: [] for plant in set(plant_names.values())}
    labeled_plants: set[str] = set()
    current_plant: str | None = None
    set_numbers = "一二三四五六七八九十"
    for row in range(1, limit + 1):
        plant_label = str(sheet.cell(row, 1).value or "").strip()
        if plant_label:
            current_plant = plant_names.get(plant_label)
            if current_plant is not None:
                labeled_plants.add(current_plant)
        if current_plant is None:
            continue
        unit_label = str(sheet.cell(row, 2).value or "").strip()
        status = str(sheet.cell(row, 3).value or "").strip()
        if not unit_label or unit_label in {"合计", "约束情况"} or not status:
            continue
        if current_plant in {"东莞厂", "清远厂"}:
            index = len(groups[current_plant])
            unit = set_numbers[index] if index < len(set_numbers) else str(index + 1)
        else:
            unit_match = re.search(r"#\s*\d+", unit_label)
            unit = unit_match.group(0).replace(" ", "") if unit_match else unit_label.replace("机组", "")
        groups[current_plant].append((unit, status))

    legacy_groups = {
        "汕头厂": [(15, "#1"), (16, "#2"), (17, "#3")],
        # 海门厂 5、6 号机随出清情况表改版加入，旧版基础信息不再使用固定行。
        "海门厂": [(20, "#1"), (21, "#2"), (22, "#3"), (23, "#4"), (24, "#5"), (25, "#6")],
        "东莞厂": [(26, "一"), (27, "二"), (28, "三"), (29, "四")],
        "清远厂": [(32, "一"), (33, "二")],
    }
    for plant, units in legacy_groups.items():
        if groups[plant]:
            continue
        for row, unit in units:
            status = str(sheet.cell(row, 3).value or "").strip()
            if status:
                groups[plant].append((unit, status))

    if "汕头厂" in labeled_plants:
        shantou = groups["汕头厂"]
        reported_units = {
            re.sub(r"\s+", "", unit).replace("１", "1").replace("２", "2")
            for unit, _ in shantou
        }
        shantou[:0] = [
            (unit, "应急备用") for unit in ("#1", "#2") if unit not in reported_units
        ]

    result: dict[str, str] = {}
    for plant, units in groups.items():
        units_by_status: dict[str, list[str]] = {}
        for unit, status in units:
            units_by_status.setdefault(status, []).append(unit)
        if units_by_status:
            unit_suffix = "套机组" if plant in {"东莞厂", "清远厂"} else "机组"
            pieces = [
                f"{'、'.join(status_units)}{unit_suffix}{status}"
                for status, status_units in units_by_status.items()
            ]
            result[plant] = "；".join(pieces) + "。"
    return result


def _operation_text_section(value: Any) -> str:
    text = str(value or "")
    if "分公司机组运行方式" not in text:
        return ""
    return text.split("分公司机组运行方式", 1)[1].split("（三）", 1)[0]


def _parse_operation_lines(section: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for match in re.finditer(
        r"(?m)^\s*(汕头|海门|东莞|清远)(?:厂)?\s*[:：]\s*(.+?)\s*$",
        section,
    ):
        content = " ".join(match.group(2).strip().split())
        if content:
            result[f"{match.group(1)}厂"] = content.rstrip("。") + "。"
    return result


def _operations_from_text(value: Any) -> dict[str, str]:
    return _parse_operation_lines(_operation_text_section(value))


def _dated_operations_from_text(value: Any, reference_date: date) -> dict[date, dict[str, str]]:
    section = _operation_text_section(value)
    date_matches = list(
        re.finditer(
            r"(?m)^\s*(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日\s*$",
            section,
        )
    )
    result: dict[date, dict[str, str]] = {}
    for index, match in enumerate(date_matches):
        year = int(match.group(1)) if match.group(1) else reference_date.year
        detected = date(year, int(match.group(2)), int(match.group(3)))
        if not match.group(1):
            if detected < reference_date - timedelta(days=180):
                detected = date(year + 1, detected.month, detected.day)
            elif detected > reference_date + timedelta(days=180):
                detected = date(year - 1, detected.month, detected.day)
        block_end = date_matches[index + 1].start() if index + 1 < len(date_matches) else len(section)
        operations = _parse_operation_lines(section[match.end() : block_end])
        if operations:
            result[detected] = operations
    return result


def _same_operation(left: str, right: str) -> bool:
    def normalized(value: str) -> str:
        return re.sub(r"\s+", "", value).replace("停备", "备用").rstrip("。")

    return normalized(left) == normalized(right)


def _operation_table(
    current_workbook: Any,
    current_date: date,
    previous_workbook: Any | None,
    previous_date: date | None,
    quick_sheet: Any | None = None,
) -> dict[str, Any]:
    quick = quick_sheet or _select_report_sheet(current_workbook)
    quick_text = _section_text(quick, DAY_NARRATIVE_MARKERS, "A4")
    dated_operations = _dated_operations_from_text(quick_text, current_date)
    workbook_operations = _operations(current_workbook)
    undated_operations = _operations_from_text(quick_text)
    current = (
        dated_operations.get(current_date)
        or workbook_operations
        or undated_operations
    )
    comparison_date = current_date - timedelta(days=1)
    comparison = dated_operations.get(comparison_date)
    if comparison is None and previous_workbook is not None and previous_date == comparison_date:
        comparison = _operations(previous_workbook)
    if comparison is None:
        comparison = {}
    dates = [_date_label(current_date), _date_label(comparison_date)]
    rows = []
    for plant in ("汕头厂", "海门厂", "东莞厂", "清远厂"):
        current_text = current.get(plant, workbook_operations.get(plant, "—"))
        comparison_text = comparison.get(plant)
        if comparison_text and current_text != "—":
            comparison_display = (
                "与前一日运行方式一致。"
                if _same_operation(current_text, comparison_text)
                else comparison_text
            )
        else:
            comparison_display = "无对比数据"
        statuses = [current_text, comparison_display]
        rows.append({"unit": plant, "statuses": statuses})
    return {"dates": dates, "rows": rows}


# 序号可能写成「2.」「2、」「（2）」，也可能没有分隔符（如「2汕头厂：」）。
ITEM_NUMBER = r"(?:[（(]?\d+[）)]?[ \t]*[.、]?[ \t]*)"
PLANT_SECTION_RE = re.compile(
    rf"[ \t]*{ITEM_NUMBER}?(?P<plant>汕头|海门|东莞)(?:电厂|厂)?[ \t]*[：:][ \t]*"
)


def _plant_sections(lines: list[str]) -> list[dict[str, str]]:
    """Split a regional narrative into per-plant sections.

    A regional block is never rendered as「粤东区域」; paragraphs that start with
    a plant name become that plant's own section, and any regional lead text
    before the first plant stays as one unlabelled section.
    """
    lead: list[str] = []
    sections: list[dict[str, list[str]]] = []
    for line in lines:
        match = PLANT_SECTION_RE.match(line)
        if match is None:
            (sections[-1]["parts"] if sections else lead).append(line)
            continue
        sections.append({"plant": f"{match.group('plant')}厂", "parts": [line[match.end():].strip()]})
    result = [{"plant": "", "text": "\n".join(lead)}] if lead else []
    for section in sections:
        body = "\n".join(part for part in section["parts"] if part)
        if body:
            result.append({"plant": section["plant"], "text": body})
    return result


def _strategy_lines(value: Any) -> list[dict[str, str]]:
    text = str(value or "")
    if "各厂报价策略与收益" in text:
        text = text.split("各厂报价策略与收益", 1)[1]
    # Regional headings can be numbered or explicit colon headings. Plant names
    # in ordinary body sentences are not section boundaries.
    regional_title = r"粤东(?:区域(?:运行策略(?:研究)?)?|策略(?:研究)?)"
    title_end = r"(?=[ \t]*(?:[:：]|\r?$))"
    if re.search(rf"(?m)^[ \t]*(?:\d+[ \t]*[.、][ \t]*)?{regional_title}{title_end}", text):
        sections = list(re.finditer(
            rf"(?m)^[ \t]*(?P<numbered>\d+[ \t]*[.、][ \t]*)?"
            rf"(?P<plant>{regional_title}{title_end}|东莞(?:电厂|厂)?)[ \t]*"
            r"(?(numbered)[:：]?|(?:[:：]|(?=\r?$)))[ \t]*", text,
        ))
        result = []
        for index, section in enumerate(sections):
            end = sections[index + 1].start() if index + 1 < len(sections) else len(text)
            lines = [line.strip() for line in text[section.end():end].splitlines() if line.strip()]
            if not lines:
                continue
            if section["plant"].startswith("粤东"):
                result.extend(_plant_sections(lines))
            else:
                result.append({"plant": "东莞厂", "text": "\n".join(lines)})
        return result
    matches = list(
        re.finditer(
            rf"(?m)^\s*{ITEM_NUMBER}?(?P<lead>结合)?\s*"
            r"(?P<plant>汕头|海门|东莞)(?:电厂|厂)?\s*[:：]?\s*",
            text,
        )
    )
    strategies: list[dict[str, str]] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        content = " ".join(text[match.end() : end].strip().split())
        if match.group("lead"):
            content = "结合" + content
        if content:
            strategies.append({"plant": f"{match.group('plant')}厂", "text": content})
    return strategies



def _reported_unit_profits(
    sheet: Any,
    plant: str,
    expected_units: tuple[str, ...],
    profit_column: int,
    summary_row: int,
    end: int,
) -> dict[str, float] | None:
    """Collect per-unit day-ahead deviation profits, or ``None`` when unreadable.

    A ``/`` placeholder means the unit has no day-ahead clearing for this day
    (a commissioning unit, for example), so that unit is simply absent from the
    result instead of invalidating the whole plant. Error values, duplicate
    rows or unknown unit labels return ``None`` so the caller keeps the source
    wording untouched.
    """

    values: dict[str, float] = {}
    seen: set[str] = set()
    for row in range(summary_row + 1, end + 1):
        if _normalized_label(_merged_header_value(sheet, row, 1)) not in {
            plant,
            plant.removesuffix("厂"),
        }:
            continue
        unit = _normalized_label(sheet.cell(row, 2).value)
        if unit == "合计":
            continue
        if unit not in expected_units or unit in seen:
            return None
        seen.add(unit)
        value = sheet.cell(row, profit_column).value
        if value is None or (isinstance(value, str) and value.strip() in {"", "/", "／"}):
            continue
        if (
            isinstance(value, bool) or not isinstance(value, (int, float))
            or not isfinite(value) or abs(value) >= 1_000_000_000_000
        ):
            return None
        values[unit] = float(value)
    return values


_STRATEGY_UNITS = {
    "汕头厂": ("#1机组", "#2机组", "#3机组"),
    "海门厂": (
        "#1机组", "#2机组", "#3机组", "#4机组", "#5机组", "#6机组",
    ),
    "东莞厂": ("一套机组", "二套机组", "三套机组", "四套机组"),
}


def _profit_cell(value):
    if value is None or (isinstance(value, str) and value.strip() in {"", "/", "／"}):
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
        return "invalid"
    return float(value)


def _native_strategy_profits(sheet, start, summary_row, end):
    mode = backend_mode()
    if mode == "python" or (mode == "auto" and not native_session_ready()):
        return None
    width = min(int(sheet.max_column or 1), 80)
    if mode == "auto" and width * (summary_row - start) < 128:
        return None
    grid = _recap_grid(sheet, start, summary_row, width)
    candidates = sorted({col for row in grid["grid"] for col, text in enumerate(row, 1)
                         if text == "边际贡献"})
    names = {name for plant in _STRATEGY_UNITS for name in (plant, plant.removesuffix("厂"))}
    rows = []
    for row in range(summary_row + 1, end + 1):
        name = _normalized_label(_merged_header_value(sheet, row, 1))
        if name in names:
            unit = _normalized_label(sheet.cell(row, 2).value)
            values = {str(c): _profit_cell(sheet.cell(row, c).value) for c in candidates}
            rows.append((name, unit, values))
    return invoke("market_payload", "strategy_profits", {
        **grid, "orders": _STRATEGY_UNITS, "rows": rows,
    })


def _reference_profit_column(sheet, start, summary_row):
    columns = set()
    for row in range(start, summary_row):
        for column in range(1, min(int(sheet.max_column or 1), 80) + 1):
            if _normalized_label(sheet.cell(row, column).value) != "边际贡献":
                continue
            if any(
                _normalized_label(_merged_header_value(sheet, parent_row, column))
                .replace("(", "（").replace(")", "）")
                in {"日前偏差", "日前偏差（较中长期）"}
                for parent_row in range(max(start, row - 3), row)
            ):
                columns.add(column)
    return columns.pop() if len(columns) == 1 else None


def _sync_strategy_profits(
    strategies: list[dict[str, str]], sheet: Any, report_date: date
) -> list[dict[str, str]]:
    """Sync complete, canonically ordered profit lists from the dated recap.

    The caller must first verify the narrative date. Unit sets must be a
    canonical prefix of the plant's fleet (海门厂 now carries 6 units); partial
    or ambiguous data leaves the original sentence intact instead of assigning
    values by row position.
    """
    if not strategies:
        return strategies
    day_range, _ = _appendix_ranges(sheet)
    _, start, _, end = range_boundaries(day_range)
    if _as_date(sheet.cell(start, 1).value) != report_date:
        return strategies
    summary_row = _find_company_summary_row(sheet)
    if summary_row is None or summary_row <= start:
        return strategies
    if not any(
        "万元" in str(sheet.cell(row, 1).value or "")
        for row in range(start, summary_row)
    ):
        return strategies

    profits = _native_strategy_profits(sheet, start, summary_row, end)
    if profits is None:
        profit_column = _reference_profit_column(sheet, start, summary_row)
        if profit_column is None:
            return strategies
    elif not profits:
        return strategies
    amount_pattern = r"[+-]?\d+(?:\.\d+)?\s*万元"
    sentence_pattern = re.compile(
        r"(?:^|(?<=[。；;]))\s*各机组(?:日前(?:偏差)?)?收益(?:分别)?为[：:]?\s*"
        rf"(?P<amounts>{amount_pattern}(?:\s*[、，,与和及]\s*{amount_pattern})+)"
        r"(?=[。；;]|$)"
    )
    result = []
    for strategy in strategies:
        expected_units = _STRATEGY_UNITS.get(strategy["plant"])
        matches = list(sentence_pattern.finditer(strategy["text"]))
        if expected_units is None or len(matches) != 1:
            result.append(strategy)
            continue
        match = matches[0]
        amounts = list(re.finditer(r"[+-]?\d+(?:\.\d+)?", match["amounts"]))
        if not 0 < len(amounts) <= len(expected_units):
            result.append(strategy)
            continue
        reported_units = expected_units[: len(amounts)]
        if profits is not None:
            ordered = profits.get(strategy["plant"], [])
            if len(ordered) != len(amounts):
                result.append(strategy)
                continue
            values = dict(zip(reported_units, ordered, strict=True))
        else:
            values = _reported_unit_profits(
                sheet, strategy["plant"], expected_units, profit_column, summary_row, end
            )
            if values is None or set(values) != set(reported_units):
                result.append(strategy)
                continue
        replacement = match["amounts"]
        for amount, unit in reversed(list(zip(amounts, reported_units))):
            replacement = (
                replacement[:amount.start()] + _display_value(values[unit], "0")
                + replacement[amount.end():]
            )
        result.append({
            **strategy,
            "text": strategy["text"][:match.start("amounts")] + replacement
            + strategy["text"][match.end("amounts"):],
        })
    return result


def _native_timeline(sheet):
    mode = backend_mode()
    if mode == "python" or (mode == "auto" and not native_session_ready()):
        return None
    if _is_new_report_layout(sheet):
        # The legacy timeline infers a 60-row recap and a Q-column boundary.
        return None
    cache = sheet_timeline_cache()
    if cache is not None and sheet in cache:
        return cache[sheet]
    # Read instantiated cells only. Calling sheet.cell on a blank rectangle
    # would grow the worksheet and change max_row for subsequent consumers.
    cells = getattr(sheet, "_cells", None)
    if not isinstance(cells, dict):
        return None
    rows = []
    # Last possible day title is 299, followed by the 60-row minimum,
    # a 100-row paragraph search, 12 title rows and a 60-row realtime scan.
    for row in range(1, 541):
        first = cells.get((row, 1))
        value = first.value if first is not None else None
        present = value not in (None, "")
        if not present and not any((c := cells.get((row, col))) is not None and c.value not in (None, "")
                                   for col in range(2, 18)):
            continue
        fmt = str(first.number_format or "") if present else ""
        title = 1 if "分公司日前出清复盘" in fmt else 2 if "分公司实时出清复盘" in fmt else 0
        text = str(value or "")
        pair = [None, None]
        if row <= 300 and ":" in text:
            for i in (0, 1):
                cell = cells.get((row, i + 2))
                number = _number(cell.value) if cell is not None else None
                if number is not None and not isfinite(number):
                    return None
                pair[i] = number
        rows.append([row, text, _as_date(value) is not None, title, True, *pair])
    result = invoke("market_payload", "report_timeline", {"rows": rows})
    if result is not None and cache is not None:
        cache[sheet] = result
    return result


def _time_rows(sheet: Any) -> list[int]:
    """Rows holding ``0:00``-``23:00`` labels, first occurrence per hour.

    Hours may be text (``8:00``) or real time values (``08:00:00``); missing the
    latter would fall back to the fixed 60-row floor in ``_appendix_ranges`` and
    silently clip the tail of an appendix that grew past it.
    """

    rows_by_hour: dict[int, int] = {}
    for row in range(1, min(int(sheet.max_row or 1), 300) + 1):
        value = str(sheet.cell(row, 1).value or "").strip()
        match = re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d(?::00)?", value)
        if match:
            rows_by_hour.setdefault(int(match.group(1)), row)
    return [rows_by_hour[hour] for hour in sorted(rows_by_hour)]


def _series(sheet: Any, energy_column: int, price_column: int) -> dict[str, list[Any] | bool]:
    if (energy_column, price_column) == (2, 3):
        timeline = _native_timeline(sheet)
        if timeline is not None:
            return {k: v.copy() if isinstance(v, list) else v for k, v in timeline["series"].items()}
    labels = [f"{hour}:00" for hour in range(24)]
    energy: list[float | None] = []
    price: list[float | None] = []
    row_by_hour = {
        int(str(sheet.cell(row, 1).value).split(":", 1)[0]): row
        for row in _time_rows(sheet)
    }
    for hour in range(24):
        row = row_by_hour.get(hour)
        energy.append(_number(sheet.cell(row, energy_column).value) if row else None)
        price.append(_number(sheet.cell(row, price_column).value) if row else None)
    ready = any(value is not None and abs(value) > 1e-9 for value in energy)
    if not ready:
        energy = [None] * len(labels)
        price = [None] * len(labels)
    return {"labels": labels, "energy": energy, "price": price, "ready": ready}


def _valid_values(values: Iterable[Any]) -> list[float]:
    return [number for value in values if (number := _meaningful_number(value)) is not None]


def _card(label: str, value: Any, unit: str, *, delta: Any = None) -> dict[str, Any]:
    number = _number(value)
    return {
        "label": label,
        "value": number,
        "unit": unit,
        "delta": _number(delta),
        "pending": number is None,
    }


def _must_run_capacity(workbook: Any | None) -> float | None:
    """Read the must-run capacity from the labelled basic-information row.

    The workbook stores capacity in MW while the report displays 万千瓦.
    Looking up the label instead of a fixed cell keeps the parser stable when
    the row moves in later daily workbooks.
    """

    if workbook is None or "基础信息" not in workbook.sheetnames:
        return None
    sheet = workbook["基础信息"]
    labels = {"必开总容量", "必开机组容量"}
    max_row = min(int(sheet.max_row or 1), 200)
    max_column = min(int(sheet.max_column or 1), 50)
    mode = backend_mode()
    cells = getattr(sheet, "_cells", None)
    scan_size = max_row * max_column
    if isinstance(cells, dict) and (
        mode == "rust" or (mode == "auto" and scan_size >= 1_000
                           and len(cells) <= scan_size // 4 and native_session_ready())
    ):
        entries = []
        for (row, column), cell in cells.items():
            value = cell.value
            if row > max_row or column > max_column or value in (None, ""):
                continue
            if isinstance(value, str) and "必" in value and "开" in value:
                entries.append((row, column, value))
            elif (number := _number(value)) is not None:
                entries.append((row, column, number if isfinite(number) else str(number)))
        result = invoke("market_payload", "must_run_capacity", {"cells": entries})
        if result is not None:
            return _number(result["capacity"])
    for row in range(1, max_row + 1):
        for column in range(1, max_column + 1):
            if _normalized_label(sheet.cell(row, column).value) not in labels:
                continue
            for value_column in range(column + 1, min(column + 3, max_column) + 1):
                capacity_mw = _number(sheet.cell(row, value_column).value)
                if capacity_mw is not None and capacity_mw >= 0:
                    return capacity_mw / 10
            return None
    return None


def _market_cards(
    current: Any,
    previous: Any | None,
    realtime: bool = False,
    must_run_workbook: Any | None = None,
) -> list[dict[str, Any]]:
    basic = current["基础信息"] if "基础信息" in current.sheetnames else None
    old_basic = previous["基础信息"] if previous and "基础信息" in previous.sheetnames else None
    daily = current["日报"] if "日报" in current.sheetnames else None
    maintenance = _number(basic["G5"].value) / 10 if basic and _number(basic["G5"].value) is not None else None
    must_run_capacity = _must_run_capacity(
        must_run_workbook if realtime else current
    )
    if realtime:
        peak = _number(daily["M5"].value) / 10 if daily and _number(daily["M5"].value) is not None else None
        valley = _number(daily["N5"].value) / 10 if daily and _number(daily["N5"].value) is not None else None
        starts = daily["D9"].value if daily else None
        return [
            _card("统调实际负荷峰值", peak, "万千瓦"),
            _card("统调实际负荷谷值", valley, "万千瓦"),
            _card("检修容量", maintenance, "万千瓦"),
            _card("市场开机", starts, "台"),
            _card("必开机组容量", must_run_capacity, "万千瓦"),
        ]
    peak = _number(basic["B5"].value) / 10 if basic and _number(basic["B5"].value) is not None else None
    valley = _number(basic["C5"].value) / 10 if basic and _number(basic["C5"].value) is not None else None
    old_peak = _number(old_basic["B5"].value) / 10 if old_basic and _number(old_basic["B5"].value) is not None else None
    old_valley = _number(old_basic["C5"].value) / 10 if old_basic and _number(old_basic["C5"].value) is not None else None
    starts = daily["D9"].value if daily else None
    return [
        _card("统调负荷峰值", peak, "万千瓦", delta=peak - old_peak if peak is not None and old_peak is not None else None),
        _card("统调负荷谷值", valley, "万千瓦", delta=valley - old_valley if valley is not None and old_valley is not None else None),
        _card("检修容量", maintenance, "万千瓦"),
        _card("市场开机", starts, "台"),
        _card("必开机组容量", must_run_capacity, "万千瓦"),
    ]


def _text_number(text: str, pattern: str) -> float | None:
    match = re.search(pattern, text)
    return float(match.group(1).replace(",", "")) if match else None


def _text_delta(text: str, pattern: str) -> float | None:
    match = re.search(pattern, text)
    if not match:
        return None
    number = float(match.group(2).replace(",", ""))
    return -number if match.group(1) in {"下降", "减少"} else number


def _market_average_price_card(text: str, *, realtime: bool = False) -> dict[str, Any]:
    if realtime:
        marker = r"(?:全省实时(?:发电侧)?(?:出清)?均价|全省日前发电侧出清均价|全天实时均价)"
        label = "全省实时均价"
    else:
        marker = r"(?:全省日前(?:发电侧)?(?:出清)?均价|全省日前均价)"
        label = "全省日前均价"
    unit = r"元\s*[/／]\s*(?:兆瓦时|MWh)"
    number = r"[+-]?\d[\d,]*(?:\.\d+)?"
    price_pattern = rf"{marker}\s*(?:为|[：:])?\s*({number})\s*{unit}"
    value = _text_number(text, price_pattern)
    delta = None
    delta_prefix = None
    # 限定在均价所在句内，避免误取后续机组或负荷的环比。
    price_match = re.search(price_pattern, text)
    tail = re.split(r"[。；;！!？?]", text[price_match.end():], maxsplit=1)[0] if price_match else ""
    prefixes = ("较日前", "环比") if realtime else ("环比", "较昨日", "较上日", "较前日")
    # 比较短语必须自成一个分句（紧跟标点或行首）：「机组报价环比上涨…」这类
    # 其他指标的比较不能改写成均价环比；同句多个比较短语时取最靠前的一个。
    boundary = r"(?:^|[，,、；;\s])"
    differences = r"(下降|上涨|上升|减少|增加|降低|升高|下跌|回落|涨|跌)"
    candidates: list[tuple[int, str, float]] = []
    for prefix in prefixes:
        for change in re.finditer(
            rf"{boundary}{prefix}\s*{differences}\s*({number})\s*{unit}",
            tail,
        ):
            amount = float(change.group(2).replace(",", ""))
            negative = change.group(1) in {"下降", "减少", "降低", "下跌", "回落", "跌"}
            candidates.append((change.start(), prefix, -amount if negative else amount))
        for flat in re.finditer(rf"{boundary}{prefix}\s*(?:基本)?(?:持平|不变)", tail):
            candidates.append((flat.start(), prefix, 0.0))
    if candidates:
        _, prefix, delta = min(candidates, key=lambda item: item[0])
        delta_prefix = "较日前" if prefix == "较日前" else "环比"
    card = _card(label, value, "元/兆瓦时", delta=delta)
    if delta_prefix is not None:
        card["delta_prefix"] = delta_prefix
    return card


def _market_cards_from_quick(
    workbook: Any,
    previous: Any | None,
    sheet: Any,
    realtime: bool = False,
    text_override: str | None = None,
    must_run_workbook: Any | None = None,
) -> list[dict[str, Any]]:
    fallback = _market_cards(
        workbook,
        previous,
        realtime=realtime,
        must_run_workbook=must_run_workbook,
    )
    fallback_by_label = {card["label"]: card for card in fallback}
    day_text = text_override or _section_text(sheet, DAY_NARRATIVE_MARKERS, "A4")
    if realtime:
        text = text_override or _section_text(sheet, "实时市场简析", "A68")
        peak = _text_number(text, r"全天(?:最大|峰值)(?:值)?(?:为|达到)?\s*([\d,.]+)\s*万千瓦")
        valley = _text_number(text, r"(?:全天)?(?:最小|谷值)(?:值)?(?:为|达到)?\s*([\d,.]+)\s*万千瓦")
        maintenance = _text_number(text, r"检修容量(?:为)?\s*([\d,.]+)\s*万千瓦")
        starts = _text_number(text, r"(?:全市场|市场)开机(?:台数)?(?:为)?\s*([\d,.]+)\s*台")
        peak_delta = _text_delta(
            text,
            r"全天(?:最大|峰值)(?:值)?(?:为|达到)?\s*[\d,.]+\s*万千瓦[^，。]*[，,]\s*较日前(下降|上涨|上升|减少|增加)\s*([\d,.]+)\s*万千瓦",
        )
        valley_delta = _text_delta(
            text,
            r"(?:全天)?(?:最小|谷值)(?:值)?(?:为|达到)?\s*[\d,.]+\s*万千瓦[^，。]*[，,]\s*较日前(下降|上涨|上升|减少|增加)\s*([\d,.]+)\s*万千瓦",
        )
        starts_delta = _text_delta(
            text,
            r"(?:全市场|市场)开机(?:台数)?(?:为)?\s*[\d,.]+\s*台[^，。]*[，,]\s*较日前(下降|上涨|上升|减少|增加)\s*([\d,.]+)\s*台",
        )
        values = {
            "统调实际负荷峰值": peak,
            "统调实际负荷谷值": valley,
            "检修容量": maintenance,
            "市场开机": starts,
        }
        deltas = {
            "统调实际负荷峰值": peak_delta,
            "统调实际负荷谷值": valley_delta,
            "市场开机": starts_delta,
        }
        cards = []
        for fallback_card in fallback:
            card = _card(
                fallback_card["label"],
                values.get(fallback_card["label"])
                if values.get(fallback_card["label"]) is not None
                else fallback_card["value"],
                fallback_card["unit"],
                delta=deltas.get(fallback_card["label"]),
            )
            if card["delta"] is not None:
                card["delta_prefix"] = "较日前"
            cards.append(card)
        cards.append(_market_average_price_card(text, realtime=True))
        return cards

    peak = _text_number(day_text, r"全天(?:最大|峰值)(?:值)?(?:为|达到)?\s*([\d,.]+)\s*万千瓦")
    valley = _text_number(day_text, r"(?:全天)?(?:最小|谷值)(?:值)?(?:为|达到)?\s*([\d,.]+)\s*万千瓦")
    maintenance = _text_number(day_text, r"检修容量(?:为)?\s*([\d,.]+)\s*万千瓦")
    starts = _text_number(day_text, r"(?:全市场|市场)开机(?:台数)?(?:为)?\s*([\d,.]+)\s*台")
    peak_delta = _text_delta(
        day_text,
        r"全天(?:最大|峰值)(?:值)?(?:为|达到)?\s*[\d,.]+\s*万千瓦[^，。]*[，,]\s*环比(下降|上涨|上升|减少|增加)\s*([\d,.]+)\s*万千瓦",
    )
    valley_delta = _text_delta(
        day_text,
        r"(?:全天)?(?:最小|谷值)(?:值)?(?:为|达到)?\s*[\d,.]+\s*万千瓦[^，。]*[，,]\s*环比(下降|上涨|上升|减少|增加)\s*([\d,.]+)\s*万千瓦",
    )
    starts_delta = _text_delta(
        day_text,
        r"(?:全市场|市场)开机(?:台数)?(?:为)?\s*[\d,.]+\s*台[^，。]*[，,]\s*环比(下降|上涨|上升|减少|增加)\s*([\d,.]+)\s*台",
    )
    specs = [
        ("统调负荷峰值", peak, "万千瓦", peak_delta),
        ("统调负荷谷值", valley, "万千瓦", valley_delta),
        ("检修容量", maintenance, "万千瓦", None),
        ("市场开机", starts, "台", starts_delta),
        (
            "必开机组容量",
            fallback_by_label["必开机组容量"]["value"],
            "万千瓦",
            None,
        ),
    ]
    cards = [
        _card(
            label,
            value if value is not None else fallback_by_label[label]["value"],
            unit,
            delta=delta if delta is not None else fallback_by_label[label].get("delta"),
        )
        for label, value, unit, delta in specs
    ]
    cards.append(_market_average_price_card(day_text))
    return cards


def _find_summary_row(sheet: Any, labels: set[str], start: int, end: int, value_column: int) -> int:
    for row in range(start, end + 1):
        label = str(sheet.cell(row, 1).value or "").strip()
        if label in labels and _number(sheet.cell(row, value_column).value) is not None:
            return row
    for row in range(start, end + 1):
        if _number(sheet.cell(row, value_column).value) is not None:
            return row
    return start


_REALTIME_HEADERS = {
    "energy": ("实时", ("电量",), False),
    "price": ("实时", ("电价",), False),
    "day_price": ("日前", ("电价",), False),
    "deviation": ("实时偏差", ("电量",), False),
    "income": ("实时偏差", ("收益",), False),
    "actual_deviation": ("实际上网偏差", ("电量",), False),
    "actual_income": ("实际上网偏差", ("收益",), False),
}
_REALTIME_ALIASES = {
    "net_price": ("电能电价", "电能均价", "电能量均价（不含容量/机制）"),
    "total_price": ("综合电价",),
}


def _realtime_summary_metrics(sheet):
    timeline = _native_timeline(sheet)
    if timeline is not None:
        realtime_range = timeline["ranges"][1]
    else:
        _, realtime_range = _reference_appendix_ranges(sheet)
    _, start, _, end = range_boundaries(realtime_range)
    if timeline is not None and "realtime_summary" in timeline:
        row = timeline["realtime_summary"]
    else:
        row = next((r for r in range(start, end + 1)
                    if _normalized_label(sheet.cell(r, 1).value) in {"分公司火电", "分公司"}), None)
    if row is None:
        return dict.fromkeys((*_REALTIME_HEADERS, *_REALTIME_ALIASES))
    if timeline is not None:
        top = max(1, start - 3)
        width = min(int(sheet.max_column or 1), 80)
        metrics = invoke("market_payload", "realtime_metrics", {
            **_recap_grid(sheet, top, row, width), "first_child": start - top,
            "values": _recap_values(sheet, row, width),
            "queries": _REALTIME_HEADERS, "aliases": _REALTIME_ALIASES,
        })
        if metrics is not None:
            return {key: _number(value) for key, value in metrics.items()}

    metrics = {}
    for key, (parent, children, exact) in _REALTIME_HEADERS.items():
        column = _find_header_column_by_hierarchy(
            sheet, parent, children, before_row=row, after_row=start, exact_parent=exact,
        )
        parser = _meaningful_number if key in ("energy", "price", "day_price") else _number
        metrics[key] = parser(sheet.cell(row, column).value) if column is not None else None
    for key, aliases in _REALTIME_ALIASES.items():
        metrics[key] = None
        for label in aliases:
            column = _find_standalone_header_column(sheet, label, before_row=row)
            if column is not None:
                metrics[key] = _number(sheet.cell(row, column).value)
                if metrics[key] is not None:
                    break
    return metrics


def _summary_cards(
    sheet: Any,
    series: dict[str, Any],
    realtime: bool = False,
    text_override: str | None = None,
    energy_metrics: dict[str, float | None] | None = None,
) -> list[dict[str, Any]]:
    energy_metrics = energy_metrics or {}
    if realtime:
        metrics = _realtime_summary_metrics(sheet)
        return [
            _card("实时出清电量", metrics["energy"], "万千瓦时"),
            _card("实时加权均价", metrics["price"], "元/兆瓦时",
                  delta=_difference(metrics["price"], metrics["day_price"])),
            _card("电能电价", metrics["net_price"], "元/兆瓦时"),
            _card("含容量综合电价", metrics["total_price"], "元/兆瓦时"),
            _card("实时较日前偏差电量", metrics["deviation"], "万千瓦时"),
            _card("实时偏差收益", metrics["income"], "万元"),
            _card("实际上网偏差电量", metrics["actual_deviation"], "万千瓦时"),
            _card("实际上网偏差收益", metrics["actual_income"], "万元"),
        ]

    metrics = _day_ahead_summary_metrics(sheet)
    return [
        _card("日前出清电量", metrics["energy"], "万千瓦时"),
        _card("日前加权均价", metrics["price"], "元/兆瓦时"),
        _day_ahead_price_card(
            "含中长期电能电价", metrics["long_term_energy_price"], metrics, "day_total_energy_price"
        ),
        _day_ahead_price_card(
            "含容量综合电价", metrics["capacity_energy_price"], metrics, "day_total_capacity_price"
        ),
        _card("较中长期偏差", metrics["deviation"], "万千瓦时"),
        _card("日前边际收益", metrics["margin"], "万元"),
        _card("中长期电量", metrics["long_term_energy"], "万千瓦时"),
        _card("中长期边际收益", metrics["long_term_margin"], "万元"),
    ]


def _day_appendix_model(sheet: Any, day_range: str, theme_colors: list[str]) -> dict[str, Any]:
    if _is_new_report_layout(sheet):
        table = _table_model(sheet, day_range, theme_colors, visible_only=True)
        table["preserve_source_rows"] = True
        table["header_rows"] = sum(not sheet.row_dimensions[row].hidden for row in range(4, 8))
        source_rows = (row for row in range(4, 72) if not sheet.row_dimensions[row].hidden)
        for source_row, row in zip(source_rows, table["rows"]):
            if source_row in {30, 31, 42, 43, 44, 45, 46}:
                row["subtable_header"] = True
            if 37 <= source_row <= 41:
                row["source_note"] = True
        return table
    table = _table_model(sheet, day_range, theme_colors)
    if ENERGY_METRICS_SHEET_NAME not in sheet.parent.sheetnames:
        return table
    source = sheet.parent[ENERGY_METRICS_SHEET_NAME]
    if source is not sheet:
        source_date = _day_sheet_date(source)
        if source_date is None or source_date != _day_sheet_date(sheet):
            return table

    # “新”可能隐藏花都行，或与“新快报”的行号不同。只认归湖紧邻的花都行。
    def guihu_row(ws: Any, cell_range: str) -> int | None:
        _, start, _, end = range_boundaries(cell_range)
        return next((r for r in range(start, min(end, ws.max_row) + 1)
                     if _normalized_label(ws.cell(r, 1).value) == "归湖光伏"), None)

    anchor = guihu_row(sheet, day_range)
    if anchor is None or sheet.row_dimensions[anchor].hidden:
        return table
    source_anchor = anchor if source is sheet else guihu_row(source, _appendix_ranges(source)[0])
    if source_anchor is None or _normalized_label(source.cell(source_anchor + 1, 1).value) != "花都光伏":
        return table

    rows = table["rows"]
    template = next((row for row in rows if row["cells"]
                     and _normalized_label(row["cells"][0]["value"]) == "归湖光伏"), None)
    if template is None:
        return table
    cells = []
    column = 1
    for cell in template["cells"]:
        value = source.cell(source_anchor + 1, column).value
        format_cell = sheet.cell(anchor, column)
        display = _display_value(value, format_cell.number_format)
        cells.append({**cell, "value": display if column > 1 else "花都光伏",
                      "style": _cell_style(format_cell, theme_colors, value=value)})
        column += cell["colspan"]
    rows[:] = [row for row in rows if not row["cells"]
               or _normalized_label(row["cells"][0]["value"]) != "花都光伏"]
    rows.insert(rows.index(template) + 1, {**template, "cells": cells})
    return table


def _appendix_ranges(sheet: Any) -> tuple[str, str]:
    timeline = _native_timeline(sheet)
    if timeline is not None:
        return tuple(timeline["ranges"])
    return _reference_appendix_ranges(sheet)


def _reference_appendix_ranges(sheet: Any) -> tuple[str, str]:
    if _is_new_report_layout(sheet):
        return NEW_DAY_AHEAD_RANGE, NEW_REALTIME_RANGE
    time_rows = _time_rows(sheet)
    first_time_row = min(time_rows) if time_rows else 68

    def title_row(marker: str, start: int, end: int) -> int | None:
        date_fallback = None
        for row in range(max(1, start), min(end, int(sheet.max_row or end)) + 1):
            cell = sheet.cell(row, 1)
            if cell.value not in (None, "") and marker in str(cell.number_format or ""):
                return row
            if date_fallback is None and _as_date(cell.value):
                date_fallback = row
        return date_fallback

    day_start = title_row("分公司日前出清复盘", 5, first_time_row - 1)
    if day_start is None:
        _, day_start, _, _ = range_boundaries(DAY_AHEAD_RANGE)
    detected_day_end = max(time_rows) if time_rows else day_start + 60
    if str(sheet.cell(detected_day_end + 1, 1).value or "").strip() == "合计":
        detected_day_end += 1
    day_end = max(day_start + 60, detected_day_end)

    realtime_text_row = None
    for row in range(day_end + 1, min(int(sheet.max_row or day_end + 60), day_end + 100) + 1):
        value = sheet.cell(row, 1).value
        if isinstance(value, str) and "实时市场简析" in value:
            realtime_text_row = row
            break
    realtime_start = title_row(
        "分公司实时出清复盘",
        (realtime_text_row + 1) if realtime_text_row else day_end + 1,
        (realtime_text_row + 12) if realtime_text_row else day_end + 20,
    )
    if realtime_start is None:
        _, realtime_start, _, _ = range_boundaries(REALTIME_RANGE)

    realtime_end = realtime_start + 16
    scan_limit = min(int(sheet.max_row or realtime_start + 40), realtime_start + 60)
    for row in range(realtime_start, scan_limit + 1):
        has_value = any(sheet.cell(row, column).value not in (None, "") for column in range(1, 18))
        if has_value:
            realtime_end = max(realtime_end, row)
        elif row >= realtime_start + 5:
            break
    return f"A{day_start}:Q{day_end}", f"A{realtime_start}:Q{realtime_end}"


def _date_in_range(sheet: Any, cell_range: str) -> date | None:
    min_col, min_row, max_col, max_row = range_boundaries(cell_range)
    for row in range(min_row, max_row + 1):
        for column in range(min_col, max_col + 1):
            detected = _as_date(sheet.cell(row, column).value)
            if detected is not None:
                return detected
    return None


@reuse_workbook_inputs
def parse_realtime_report_workbook_for_date(
    path: str | Path,
    target_date: date,
) -> dict[str, Any]:
    """Parse the report sheet whose realtime appendix matches ``target_date``.

    A source workbook can contain several numbered quick-report revisions.  The
    latest sheet is not always the one that owns the requested D-1 appendix, so
    matching the embedded appendix date is more reliable than matching a sheet
    name or file modification time.
    """

    source = Path(path).expanduser().resolve()
    if source.suffix.lower() != ".xlsx" or not source.is_file():
        raise ValueError(f"D-1 实时输入表不存在或格式不正确：{source}")
    workbook = load_workbook(source, data_only=True, read_only=False)
    candidates = [
        workbook[name]
        for name in workbook.sheetnames
        if name == SHEET_NAME
        or _is_new_report_layout(workbook[name])
        or (
            name.strip().startswith(FALLBACK_SHEET_PREFIX)
            and _looks_like_report_sheet(workbook[name])
        )
    ]
    matches: list[Any] = []
    detected_dates: list[date] = []
    for sheet in candidates:
        _, realtime_range = _appendix_ranges(sheet)
        detected = _date_in_range(sheet, realtime_range)
        if detected is not None:
            detected_dates.append(detected)
        if detected == target_date:
            matches.append(sheet)

    if not matches:
        labels = "、".join(sorted({value.isoformat() for value in detected_dates})) or "未识别"
        raise ValueError(
            f"D-1 实时输入表中未找到 {target_date.isoformat()} 的实时附表"
            f"（已识别：{labels}）。"
        )

    def version_key(sheet: Any) -> tuple[int, int]:
        match = re.search(r"\((\d+)\)\s*$", sheet.title)
        version = int(match.group(1)) if match else 0
        return version, workbook.sheetnames.index(sheet.title)

    selected = max(matches, key=version_key)
    return parse_daily_report_workbook(source, sheet_name=selected.title)


@with_native_session
@reuse_workbook_inputs
def parse_daily_report_workbook(
    path: str | Path,
    previous_path: str | Path | None = None,
    sheet_name: str | None = None,
    realtime_day_ahead_path: str | Path | None = None,
) -> dict[str, Any]:
    source = _workbook_source(path)
    workbook = load_workbook(source, data_only=True, read_only=False)
    sheet = _select_report_sheet(workbook, sheet_name)
    theme_colors = _theme_colors(workbook)
    report_date = _report_date_from_sheet(sheet, source)
    warnings = _workbook_date_warnings(source, report_date, sheet.title)

    previous_source = Path(previous_path).resolve() if previous_path else find_previous_workbook(source, report_date)
    previous_workbook = None
    previous_date = None
    if previous_source and previous_source.is_file():
        try:
            previous_workbook = load_comparison_workbook(previous_source)
            previous_sheet = _select_report_sheet(previous_workbook)
            previous_date = _day_sheet_date(previous_sheet)
            if previous_date is None:
                match = WORKBOOK_DATE_RE.search(previous_source.name)
                if match:
                    previous_date = date(
                        int(match["year"]), int(match["month"]), int(match["day"])
                    )
            if "基础信息" not in previous_workbook.sheetnames:
                previous_workbook = None
                previous_date = None
        except Exception:
            previous_workbook = None
            previous_date = None

    day_series = _series(sheet, 2, 3)
    realtime_series = {
        "labels": [f"{hour}:00" for hour in range(24)],
        "energy": [None] * 24,
        "price": [None] * 24,
        "ready": False,
    }
    market_previous = (
        previous_workbook
        if previous_date == report_date - timedelta(days=1)
        else None
    )
    day_ahead_appendix_range, realtime_appendix_range = _appendix_ranges(sheet)
    realtime_date = _date_in_range(sheet, realtime_appendix_range)
    realtime_comparison_workbook, realtime_comparison_source = (
        _realtime_day_ahead_workbook(
            source,
            realtime_date,
            realtime_day_ahead_path,
        )
    )
    energy_metrics = _energy_comparison_metrics(
        workbook,
        realtime_comparison_workbook,
    )
    dated_day_narrative = _dated_day_narrative(workbook, report_date)
    day_narrative_text = dated_day_narrative or _section_text(sheet, DAY_NARRATIVE_MARKERS, "A4")
    # The main 快报 owns this section, even when a same-day snapshot follows it.
    quick_report_narrative = _dated_day_narrative(
        workbook, report_date, sheet_name=FALLBACK_SHEET_PREFIX
    )
    quick_report_strategies = _strategy_lines(quick_report_narrative)
    strategies = quick_report_strategies or _strategy_lines(day_narrative_text)
    if quick_report_strategies or dated_day_narrative is not None:
        strategies = _sync_strategy_profits(strategies, sheet, report_date)
    realtime_narrative_text = _date_matched_realtime_narrative(
        workbook,
        realtime_date or report_date,
        sheet,
    )
    day_summary_text = _date_matched_company_summary(
        workbook,
        report_date,
        day_narrative_text,
    )
    return {
        "report_date": report_date.isoformat(),
        "report_date_label": _date_label(report_date),
        "source_path": str(source),
        "source_sheet": sheet.title,
        "realtime_date": realtime_date.isoformat() if realtime_date else None,
        "realtime_energy_comparison_source_path": (
            str(realtime_comparison_source) if realtime_comparison_source else None
        ),
        "realtime_energy_comparison_date": (
            realtime_date.isoformat()
            if realtime_comparison_source is not None and realtime_date is not None
            else None
        ),
        "previous_path": str(previous_source) if previous_source else None,
        "warnings": warnings,
        "market": {
            "day_ahead": _market_cards_from_quick(
                workbook,
                market_previous,
                sheet,
                text_override=day_narrative_text,
            ),
            "realtime": _market_cards_from_quick(
                workbook,
                market_previous,
                sheet,
                realtime=True,
                text_override=realtime_narrative_text,
                must_run_workbook=realtime_comparison_workbook,
            ),
        },
        "operations": _operation_table(
            workbook,
            report_date,
            previous_workbook,
            previous_date,
            quick_sheet=sheet,
        ),
        "day_ahead": {
            "cards": _summary_cards(
                sheet,
                day_series,
                text_override=day_summary_text,
                energy_metrics=energy_metrics,
            ),
            "series": day_series,
        },
        "realtime": {
            "cards": _summary_cards(
                sheet,
                realtime_series,
                realtime=True,
                energy_metrics=energy_metrics,
            ),
            "series": realtime_series,
        },
        "strategies": strategies,
        "appendices": {
            "day_ahead": _day_appendix_model(sheet, day_ahead_appendix_range, theme_colors),
            "realtime": _table_model(
                sheet, realtime_appendix_range, theme_colors,
                visible_only=_is_new_report_layout(sheet),
            ),
        },
    }


def parse_company_clearing_workbook(path: str | Path) -> list[dict[str, Any]]:
    """Compatibility helper returning the company-fire 24-point day-ahead curve."""
    data = parse_daily_report_workbook(path)
    series = data["day_ahead"]["series"]
    return [
        {
            "time": label,
            "hour": index,
            "unit": "分公司火电",
            "energy_10k_kwh": series["energy"][index],
            "price_yuan_mwh": series["price"][index],
        }
        for index, label in enumerate(series["labels"])
    ]
