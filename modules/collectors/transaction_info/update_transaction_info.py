#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
import uuid
import zipfile
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from xml.etree import ElementTree

import openpyxl
from openpyxl.utils import column_index_from_string, get_column_letter
from openpyxl.utils.datetime import from_excel, to_excel
from playwright.sync_api import sync_playwright


SCRIPT_DIR = Path(__file__).resolve().parent
WORKSPACE_DIR = SCRIPT_DIR.parents[2]
if str(WORKSPACE_DIR) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_DIR))
from shared.excel.read_context import launch_read_context
from shared.excel.parallel_reads import read_many
from shared.native.domain import invoke as _native_payload
from shared.native.domain import with_native_session
from shared.native import workbook as native_workbook
from shared.auth.loader import load_login_module
from shared.common.dates import parse_date_input
from shared.auth.credentials import apply_credentials
from shared.excel.read import read_cell_snapshots
from shared.common.file_dialogs import FileDialogState
from shared.excel.workbook_defaults import annual_workbook
from shared.native.excel import load_value_workbook
from shared.common.cancellation import TaskCancelled, checkpoint
from shared.excel.workbook_commit import (
    FileFingerprint, assert_workbook_unchanged, commit_workbooks, workbook_fingerprint,
)

BASE_URL = "https://xhxt.chng.com.cn"
APP_URL = f"{BASE_URL}/gdfire/PublicDataManage/SpotReport"
LOAD_API_URL = f"{BASE_URL}/gdfire/api/data/net/load"
from shared.common.storage import data_path

PROFILE_DIR = data_path(SCRIPT_DIR / ".browser-profile")
AUTH_STATE_PATH = data_path(SCRIPT_DIR / "auth_state.json")
AUTH_LOCK_PATH = Path(str(AUTH_STATE_PATH) + ".lock")
CONFIG_PATH = data_path(SCRIPT_DIR / "config.json")
FALLBACK_CONFIG_PATH = data_path(WORKSPACE_DIR / "modules" / "collectors" / "online_energy" / "config.json")

SHEET_NAME = "Sheet1"
DEFAULT_PROVINCE_AREA_ID = "044"
DATE_OFFSET_DAYS = 3
GROUP_HEIGHT = 7
CATEGORY_ORDER = ("统调", "B类", "西电", "A类", "地方电", "粤港联络线")
LOAD_TYPE_BY_CATEGORY = {
    "统调": "1",
    "B类": "6",
    "西电": "4",
    "A类": "2",
    "地方电": "3",
    "粤港联络线": "5",
}
DAY_AHEAD_REQUIRED = ("统调", "B类", "A类", "地方电", "粤港联络线")


@dataclass(frozen=True, slots=True)
class Config:
    username: str = ""
    password: str = ""
    headless: bool = True


@dataclass(frozen=True, slots=True)
class DailyLoadPair:
    day_ahead_date: date
    actual_date: date
    day_ahead: dict[str, tuple[int | float, ...]]
    actual: dict[str, tuple[int | float, ...]]


@dataclass(frozen=True, slots=True)
class WorkbookTail:
    start_row: int
    day_ahead_date: date
    actual_date: date


@dataclass(frozen=True, slots=True)
class PreparedWorkbook:
    original: Path
    temporary: Path
    source_fingerprint: FileFingerprint
    first_row: int
    last_row: int
    pairs: tuple[DailyLoadPair, ...]
    cell_expectations: tuple[tuple[str, int | float, str], ...] = ()
    preserved_cells: dict[str, tuple[Any, str]] = field(default_factory=dict)
    categories: tuple[str, ...] = CATEGORY_ORDER
    date_encodings: tuple[str, str] = ("serial", "serial")
    date_number_formats: tuple[str, str] | None = None


@dataclass(frozen=True, slots=True)
class WorkbookGroup:
    tail: WorkbookTail
    cells: dict[str, tuple[Any, str]]
    formulas: dict[str, tuple[Any, str]] = field(default_factory=dict)
    categories: tuple[str, ...] = CATEGORY_ORDER


def log(message: str) -> None:
    print(message, flush=True)


def _load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    return payload if isinstance(payload, dict) else {}


def load_config() -> Config:
    raw = apply_credentials({**_load_json(FALLBACK_CONFIG_PATH), **_load_json(CONFIG_PATH)})
    return Config(
        username=str(raw.get("username") or ""),
        password=str(raw.get("password") or ""),
        headless=bool(raw.get("headless", True)),
    )


def load_auth_module():
    return load_login_module(
        WORKSPACE_DIR,
        module_name="transaction_info_auth",
        state_dir=SCRIPT_DIR,
        config_path=CONFIG_PATH,
        app_url=APP_URL,
    )


def validate_date(value: str) -> date:
    return parse_date_input(value)


def date_range(start_date: date, end_date: date) -> tuple[date, ...]:
    if end_date < start_date:
        raise ValueError("结束日期不能早于开始日期。")
    return tuple(
        start_date + timedelta(days=offset)
        for offset in range((end_date - start_date).days + 1)
    )


def _number(value: Any, *, label: str) -> int | float:
    if value in (None, "", "-") or isinstance(value, bool):
        raise RuntimeError(f"{label}为空。")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"{label}不是有效数值：{value!r}") from exc
    if not math.isfinite(number):
        raise RuntimeError(f"{label}不是有限数值：{value!r}")
    rounded = round(number, 10)
    if rounded.is_integer():
        return int(rounded)
    return rounded


def _payload_rows(dataset: dict[str, Any]) -> list[dict[str, Any]]:
    data = dataset.get("data")
    if isinstance(data, dict):
        rows = data.get("dataNetLoadDTOList") or []
    else:
        rows = []
    if not isinstance(rows, list):
        raise RuntimeError("市场负荷接口返回格式异常。")
    return [row for row in rows if isinstance(row, dict)]


def select_dated_record(records, target: date, *, label: str):
    """Require one explicitly dated source record; never infer a missing date."""
    matching = []
    for record in records if isinstance(records, list) else ():
        if not isinstance(record, dict):
            continue
        try:
            source_date = date.fromisoformat(str(record.get("date") or "")[:10])
        except ValueError:
            continue
        if source_date == target:
            matching.append(record)
    if not matching:
        raise RuntimeError(f"{target.isoformat()} {label}没有返回对应日期数据。")
    if len(matching) != 1:
        raise RuntimeError(f"{target.isoformat()} {label}返回重复日期记录，无法唯一确定数据。")
    return matching[0]


def summarize_load_type(
    dataset: dict[str, Any],
    load_type: str,
    run_date: date,
    *,
    period_list_key: str,
    label: str,
) -> tuple[int | float, ...]:
    result = _native_payload("market_payload", "transaction_load_summary", {"dataset": dataset, "load_type": load_type, "date": run_date.isoformat(), "period_key": period_list_key, "label": label})
    if result is not None:
        return tuple(result)
    series = next(
        (row for row in _payload_rows(dataset) if str(row.get("loadType") or "") == load_type),
        None,
    )
    if series is None:
        available = "、".join(
            sorted({str(row.get("loadType")) for row in _payload_rows(dataset) if row.get("loadType") is not None})
        )
        raise RuntimeError(
            f"{run_date.isoformat()} {label}缺少 loadType={load_type}，"
            f"可用类型：{available or '无'}"
        )
    periods = series.get(period_list_key) or []
    if not isinstance(periods, list):
        periods = []
    summary = select_dated_record(periods, run_date, label=f"loadType={load_type} {label}")
    values = tuple(
        _number(summary.get(field), label=f"{run_date.isoformat()} {label} loadType={load_type} {field}")
        for field in ("max", "min", "avg", "sum")
    )
    # 网页的总电量单位是亿 kWh，目标工作簿按 MWh 存储。
    return (*values[:3], _number(values[3] * 100_000, label=f"{run_date.isoformat()} {label} 总电量"))


def parse_load_dataset(
    dataset: dict[str, Any],
    run_date: date,
    *,
    day_ahead: bool,
) -> dict[str, tuple[int | float, ...]]:
    categories = DAY_AHEAD_REQUIRED if day_ahead else CATEGORY_ORDER
    period_key = "forecastPeriodList" if day_ahead else "actualPeriodList"
    label = "日前" if day_ahead else "实际"
    return {
        category: summarize_load_type(
            dataset,
            LOAD_TYPE_BY_CATEGORY[category],
            run_date,
            period_list_key=period_key,
            label=label,
        )
        for category in categories
    }


def build_daily_load_pair(
    day_ahead_date: date,
    day_payload: dict[str, Any],
    actual_payload: dict[str, Any],
) -> DailyLoadPair:
    actual_date = day_ahead_date - timedelta(days=DATE_OFFSET_DAYS)
    actual = parse_load_dataset(actual_payload, actual_date, day_ahead=False)
    day_ahead = parse_load_dataset(day_payload, day_ahead_date, day_ahead=True)
    return DailyLoadPair(
        day_ahead_date=day_ahead_date,
        actual_date=actual_date,
        day_ahead=day_ahead,
        actual=actual,
    )


def fetch_load_dataset(context, auth, run_date: date, *, day_ahead: bool) -> dict[str, Any]:
    params: dict[str, Any] = {
        "startDate": run_date.isoformat(),
        "endDate": run_date.isoformat(),
        "provinceAreaId": DEFAULT_PROVINCE_AREA_ID,
        "timeSegment": 2,
    }
    if day_ahead:
        params["type"] = 1
    response = context.request.get(LOAD_API_URL, params=params, timeout=60_000)
    return auth.parse_json_response(
        response,
        f"读取{'日前' if day_ahead else '实际'}市场负荷 {run_date.isoformat()}",
    )


def collect_pairs(
    start_date: date,
    end_date: date,
    *,
    config: Config | None = None,
) -> tuple[DailyLoadPair, ...]:
    config = config or load_config()
    auth = load_auth_module()
    pairs: list[DailyLoadPair] = []
    with auth.AuthStateLock():
        with sync_playwright() as playwright:
            context = launch_read_context(playwright, auth, headless=config.headless)
            try:
                auth.ensure_login(context, config)
                dates = date_range(start_date, end_date)
                for offset in range(0, len(dates), 14):
                    batch = dates[offset:offset + 14]
                    for day_ahead_date in batch:
                        actual_date = day_ahead_date - timedelta(days=DATE_OFFSET_DAYS)
                        log(f"正在读取：日前 {day_ahead_date.isoformat()} / 实际 {actual_date.isoformat()}")
                    payloads = read_many(context, *(
                        lambda reader, day=day, day_ahead=day_ahead:
                            fetch_load_dataset(reader, auth, day, day_ahead=day_ahead)
                        for day_ahead_date in batch
                        for day, day_ahead in (
                            (day_ahead_date, True),
                            (day_ahead_date - timedelta(days=DATE_OFFSET_DAYS), False),
                        )
                    ))
                    pairs.extend(
                        build_daily_load_pair(day, day_payload, actual_payload)
                        for day, day_payload, actual_payload in zip(batch, payloads[::2], payloads[1::2], strict=True)
                    )
                auth.save_auth_state(context)
            finally:
                context.close()
    return tuple(pairs)


def _as_date(value: Any, *, epoch, reference: date | None = None) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value == int(value) and 10_000_000 <= value <= 99_999_999:
            try:
                return datetime.strptime(str(int(value)), "%Y%m%d").date()
            except ValueError:
                return None
        if value == int(value) and 101 <= value <= 1231:
            # 历史模板用 MMDD 数字；必须有已确认的年份，不能按 Excel 序号解读。
            if reference is None:
                return None
            try:
                return date(reference.year, int(value) // 100, int(value) % 100)
            except ValueError:
                return None
        try:
            converted = from_excel(value, epoch)
        except (TypeError, ValueError, OverflowError):
            return None
        return converted.date() if isinstance(converted, datetime) else converted
    if isinstance(value, str):
        for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d"):
            try:
                return datetime.strptime(value.strip(), fmt).date()
            except ValueError:
                pass
    return None


def _read_workbook_groups(path: Path) -> dict[date, WorkbookGroup]:
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Excel 文件不存在：{path}")
    if path.suffix.lower() != ".xlsx":
        raise ValueError(f"仅支持 .xlsx 工作簿：{path}")
    native_scan = native_workbook.scan_transaction(path, SHEET_NAME)
    if native_scan is not None and any(
        entry[2] == "f_complex"
        for _, raw_cells in (native_scan.get("rows") or ())
        for entry in raw_cells
    ):
        native_scan = None
    if native_scan is not None:
        if native_scan.get("sheet_missing"):
            raise RuntimeError(f"工作簿中没有工作表 {SHEET_NAME}。")
        epoch, formats, date_flags, td_flags = native_workbook.resolve_formats(native_scan)
        groups = {}
        tail = None
        cells, formulas, labels, right_labels = {}, {}, [], []

        def finish_group():
            if tail is None:
                return
            if (len(labels) != len(CATEGORY_ORDER) or set(labels) != set(CATEGORY_ORDER)
                    or right_labels != labels):
                raise RuntimeError(f"最后一组字段顺序异常或历史组不完整：第 {tail.start_row} 行。")
            if tail.day_ahead_date - tail.actual_date != timedelta(days=DATE_OFFSET_DAYS):
                raise RuntimeError(f"第 {tail.start_row} 行日期不符合 D / D-{DATE_OFFSET_DAYS}。")
            if tail.day_ahead_date in groups:
                raise ValueError(f"工作簿存在重复日前日期：{tail.day_ahead_date}")
            groups[tail.day_ahead_date] = WorkbookGroup(tail, dict(cells), dict(formulas), tuple(labels))

        def decode_entry(entry, *, cached: bool = False):
            if entry is None:
                return None, "General", False
            is_formula = entry[2] == "f"
            style = int(entry[3])
            if is_formula:
                if cached:
                    c_val, c_kind = (entry[4], entry[5]) if len(entry) >= 6 else (None, "")
                    val, fmt = native_workbook.decode_cell(
                        c_val, c_kind, style,
                        epoch=epoch, formats=formats, date_flags=date_flags, td_flags=td_flags,
                    )
                    return val, fmt or "General", True
                fmt = (formats[style] if style < len(formats) else None) or "General"
                return entry[1], fmt, True
            val, fmt = native_workbook.decode_cell(
                entry[1], entry[2], style,
                epoch=epoch, formats=formats, date_flags=date_flags, td_flags=td_flags,
            )
            return val, fmt or "General", False

        for row, raw_cells in native_scan.get("rows") or ():
            row = int(row)
            row_map = {int(entry[0]): entry for entry in raw_cells}
            col4_val, _, _ = decode_entry(row_map.get(4))
            col11_val, _, _ = decode_entry(row_map.get(11))
            if col4_val == "统调" and col11_val == "统调":
                reference = tail.day_ahead_date + timedelta(days=1) if tail else None
                c_date_val, _, _ = decode_entry(row_map.get(3), cached=True)
                j_date_val, _, _ = decode_entry(row_map.get(10), cached=True)
                day = _as_date(c_date_val, epoch=epoch, reference=reference)
                actual = _as_date(j_date_val, epoch=epoch,
                                  reference=day - timedelta(days=DATE_OFFSET_DAYS) if day else None)
                if day is None or actual is None:
                    raise RuntimeError(f"第 {row} 行日期无法识别；简写日期需要前一组完整日期，日期公式需要有效缓存。")
                finish_group()
                tail = WorkbookTail(row, day, actual)
                cells, formulas, labels, right_labels = {}, {}, [], []
            if tail is not None and row < tail.start_row + len(CATEGORY_ORDER):
                category = col4_val
                labels.append(col4_val)
                right_labels.append(col11_val)
                columns = (() if category == "西电" else (5, 6, 7, 8)) + (12, 13, 14, 15)
                for column in columns:
                    val, fmt, is_formula = decode_entry(row_map.get(column))
                    reference = f"{get_column_letter(column)}{row}"
                    if is_formula:
                        formulas[reference] = (val, fmt)
                    else:
                        cells[reference] = (val, fmt)
        finish_group()
        if not groups:
            raise RuntimeError(f"{SHEET_NAME} 中未找到可接续的日前/实际数据组。")
        if list(groups) != sorted(groups):
            raise ValueError("工作簿日期组未按日期递增，停止写入。")
        return groups
    workbook = openpyxl.load_workbook(path, data_only=False, read_only=True)
    cached = openpyxl.load_workbook(path, data_only=True, read_only=True)
    try:
        if SHEET_NAME not in workbook.sheetnames:
            raise RuntimeError(f"工作簿中没有工作表 {SHEET_NAME}。")
        groups = {}
        tail = None
        cells, formulas, labels, right_labels = {}, {}, [], []

        def finish_group():
            if tail is None:
                return
            if (len(labels) != len(CATEGORY_ORDER) or set(labels) != set(CATEGORY_ORDER)
                    or right_labels != labels):
                raise RuntimeError(f"最后一组字段顺序异常或历史组不完整：第 {tail.start_row} 行。")
            if tail.day_ahead_date - tail.actual_date != timedelta(days=DATE_OFFSET_DAYS):
                raise RuntimeError(f"第 {tail.start_row} 行日期不符合 D / D-{DATE_OFFSET_DAYS}。")
            if tail.day_ahead_date in groups:
                raise ValueError(f"工作簿存在重复日前日期：{tail.day_ahead_date}")
            groups[tail.day_ahead_date] = WorkbookGroup(tail, dict(cells), dict(formulas), tuple(labels))

        for row, (values, date_values) in enumerate(zip(
            workbook[SHEET_NAME].iter_rows(min_col=3, max_col=15),
            cached[SHEET_NAME].iter_rows(min_col=3, max_col=10),
        ), start=1):
            if values[1].value == "统调" and values[8].value == "统调":
                reference = tail.day_ahead_date + timedelta(days=1) if tail else None
                day = _as_date(date_values[0].value, epoch=workbook.epoch, reference=reference)
                actual = _as_date(date_values[7].value, epoch=workbook.epoch,
                                  reference=day - timedelta(days=DATE_OFFSET_DAYS) if day else None)
                if day is None or actual is None:
                    raise RuntimeError(f"第 {row} 行日期无法识别；简写日期需要前一组完整日期，日期公式需要有效缓存。")
                finish_group()
                tail = WorkbookTail(row, day, actual)
                cells, formulas, labels, right_labels = {}, {}, [], []
            if tail is not None and row < tail.start_row + len(CATEGORY_ORDER):
                category = values[1].value
                labels.append(values[1].value)
                right_labels.append(values[8].value)
                columns = (() if category == "西电" else (5, 6, 7, 8)) + (12, 13, 14, 15)
                for column in columns:
                    cell = values[column - 3]
                    reference = f"{get_column_letter(column)}{row}"
                    if cell.data_type == "f":
                        # 公式始终只读：覆盖开关也不改写，并参与保存后回读校验。
                        formulas[reference] = (cell.value, cell.number_format or "General")
                    else:
                        cells[reference] = (cell.value, cell.number_format or "General")
        finish_group()
        if not groups:
            raise RuntimeError(f"{SHEET_NAME} 中未找到可接续的日前/实际数据组。")
        if list(groups) != sorted(groups):
            raise ValueError("工作簿日期组未按日期递增，停止写入。")
        return groups
    finally:
        workbook.close()
        cached.close()


def inspect_workbook_tail(path: Path) -> WorkbookTail:
    return next(reversed(_read_workbook_groups(path).values())).tail


def resolve_start_date(path: Path, requested: date | None, *, groups: dict[date, WorkbookGroup] | None = None) -> date:
    if groups is None:
        groups = _read_workbook_groups(path)
    pending = [day for day, group in groups.items()
               if any(value in (None, "") for value, _ in group.cells.values())]
    expected = min(pending) if pending else max(groups) + timedelta(days=1)
    # 历史日期组仍允许指定用于原地补录；其余输入必须保持日期连续。
    if requested is not None and requested not in groups and requested != expected:
        raise ValueError(
            f"为保持日期连续，开始日期必须是 {expected.isoformat()}；"
            f"当前输入为 {requested.isoformat()}。"
        )
    return expected


def _pending_dates(path: Path, start_date: date | None, end_date: date, *, overwrite: bool,
                   groups: dict[date, WorkbookGroup] | None = None) -> tuple[date, ...]:
    if groups is None:
        groups = _read_workbook_groups(path)
    tail_day = max(groups)
    if start_date is not None:
        resolve_start_date(path, start_date, groups=groups)
        if end_date < start_date:
            raise ValueError("结束日期不能早于开始日期。")
    history = [day for day, group in groups.items()
               if day <= end_date and (start_date is None or day >= start_date)
               and any(value in (None, "") or (start_date is not None and overwrite)
                       for value, _ in group.cells.values())]
    future = date_range(tail_day + timedelta(days=1), end_date) if end_date > tail_day else ()
    return tuple(history) + future


def _collect_pending_pairs(days: tuple[date, ...], *, config: Config | None) -> tuple[DailyLoadPair, ...]:
    # Fetch only the incomplete historical dates and consecutive new intervals.
    pairs = []
    start = previous = None
    for day in days:
        if previous is not None and day != previous + timedelta(days=1):
            pairs.extend(collect_pairs(start, previous, config=config))
            start = None
        if start is None:
            start = day
        previous = day
    if start is not None:
        pairs.extend(collect_pairs(start, previous, config=config))
    return tuple(pairs)


MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


def xlsx_sheet_paths(path: Path) -> dict[str, str]:
    native = native_workbook.sheet_paths(path)
    if native is not None:
        return native
    with zipfile.ZipFile(path) as archive:
        workbook_root = ElementTree.fromstring(archive.read("xl/workbook.xml"))
        rels_root = ElementTree.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
    relationships = {
        rel.attrib["Id"]: rel.attrib["Target"]
        for rel in rels_root.findall(f"{{{PACKAGE_REL_NS}}}Relationship")
    }
    result: dict[str, str] = {}
    sheets = workbook_root.find(f"{{{MAIN_NS}}}sheets")
    if sheets is None:
        return result
    for sheet in sheets.findall(f"{{{MAIN_NS}}}sheet"):
        rel_id = sheet.attrib.get(f"{{{REL_NS}}}id")
        target = relationships.get(str(rel_id), "").lstrip("/")
        if target:
            result[str(sheet.attrib.get("name") or "")] = (
                target if target.startswith("xl/") else f"xl/{target}"
            )
    return result


_ROW_XML_PATTERN = re.compile(r'<row\b(?=[^>]*\br="(\d+)")[^>]*>.*?</row>', re.DOTALL)
_CELL_STYLE_PATTERN = re.compile(r'\bs="([^"]+)"')
_CELL_OPENING_PATTERN = re.compile(r'<c\b[^>]*\br="([A-Z]+)\d+"')
_CELL_PREFIX_PATTERN = re.compile(r"[A-Z]+")
_CELL_PATTERN_CACHE: dict[str, re.Pattern[str]] = {}


def _build_row_index(xml_text: str) -> dict[str, str]:
    index: dict[str, str] = {}
    for match in _ROW_XML_PATTERN.finditer(xml_text):
        index.setdefault(match.group(1), match.group(0))
    return index


def _row_xml(xml_text: str, row_number: int, *, row_index: dict[str, str] | None = None) -> str:
    if row_index is None:
        key = str(row_number)
        for match in _ROW_XML_PATTERN.finditer(xml_text):
            if match.group(1) == key:
                return match.group(0)
        raise RuntimeError(f"工作表 XML 未找到模板第 {row_number} 行。")
    row_xml = row_index.get(str(row_number))
    if row_xml is None:
        raise RuntimeError(f"工作表 XML 未找到模板第 {row_number} 行。")
    return row_xml


def _renumber_row(row_xml: str, source_row: int, target_row: int) -> str:
    row_xml = re.sub(
        rf'(<row\b[^>]*\br="){source_row}("[^>]*>)',
        rf'\g<1>{target_row}\2',
        row_xml,
        count=1,
    )
    return re.sub(rf'([A-Z]+){source_row}(?=")', rf'\g<1>{target_row}', row_xml)


def _cell_pattern(cell_ref: str) -> re.Pattern[str]:
    pattern = _CELL_PATTERN_CACHE.get(cell_ref)
    if pattern is None:
        pattern = re.compile(
            rf'<c\b(?=[^>]*\br="{re.escape(cell_ref)}")[^>]*(?:>.*?</c>|/>)',
            re.DOTALL,
        )
        _CELL_PATTERN_CACHE[cell_ref] = pattern
    return pattern


def _replace_numeric_cell(row_xml: str, cell_ref: str, value: int | float) -> str:
    pattern = _cell_pattern(cell_ref)
    match = pattern.search(row_xml)
    if match is None:
        # Excel 会省略无样式的空白输入单元格；按列序只插入本次需要的数值格，
        # 保留该行其它单元格与行属性，不再因为缺格直接报错。
        column = column_index_from_string(_CELL_PREFIX_PATTERN.match(cell_ref)[0])
        insertion = row_xml.rfind("</row>")
        for existing in _CELL_OPENING_PATTERN.finditer(row_xml):
            if column_index_from_string(existing[1]) > column:
                insertion = existing.start()
                break
        replacement = f'<c r="{cell_ref}"><v>{format(float(value), ".15g")}</v></c>'
        return row_xml[:insertion] + replacement + row_xml[insertion:]
    style_match = _CELL_STYLE_PATTERN.search(match.group(0))
    style = f' s="{style_match.group(1)}"' if style_match else ""
    replacement = f'<c r="{cell_ref}"{style}><v>{format(float(value), ".15g")}</v></c>'
    return row_xml[: match.start()] + replacement + row_xml[match.end() :]


def _date_encoding(cell) -> str:
    if openpyxl.styles.numbers.is_date_format(cell.number_format):
        return "serial"
    value = cell.value
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 101 <= value <= 1231:
        return "md"
    # General-formatted dates must remain human-readable, including date
    # formulas or text dates in old templates, rather than bare Excel serials.
    return "ymd"


def _encoded_date(day: date, epoch, encoding: str) -> int | float:
    if encoding == "md":
        return day.month * 100 + day.day
    if encoding == "ymd":
        return day.year * 10000 + day.month * 100 + day.day
    return to_excel(day, epoch)


def _build_group_rows(
    xml_text: str,
    *,
    template_start: int,
    target_start: int,
    pair: DailyLoadPair,
    epoch,
    row_index: dict[str, str] | None = None,
    categories: tuple[str, ...] = CATEGORY_ORDER,
    date_encodings: tuple[str, str] = ("serial", "serial"),
) -> str:
    rows: list[str] = []
    for offset, category in enumerate(categories):
        source_row = template_start + offset
        target_row = target_start + offset
        row_xml = _renumber_row(_row_xml(xml_text, source_row, row_index=row_index), source_row, target_row)
        if offset == 0:
            row_xml = _replace_numeric_cell(
                row_xml, f"C{target_row}", _encoded_date(pair.day_ahead_date, epoch, date_encodings[0])
            )
            row_xml = _replace_numeric_cell(
                row_xml, f"J{target_row}", _encoded_date(pair.actual_date, epoch, date_encodings[1])
            )
        if category != "西电":
            for column, value in zip(("E", "F", "G", "H"), pair.day_ahead[category]):
                row_xml = _replace_numeric_cell(row_xml, f"{column}{target_row}", value)
        for column, value in zip(("L", "M", "N", "O"), pair.actual[category]):
            row_xml = _replace_numeric_cell(row_xml, f"{column}{target_row}", value)
        rows.append(row_xml)
    return "".join(rows)


def _native_append_rows(template_start, pairs, epoch, categories=CATEGORY_ORDER,
                        date_encodings=("serial", "serial")):
    first_row = template_start + GROUP_HEIGHT
    native_rows = []
    for index, pair in enumerate(pairs):
        for offset, category in enumerate(categories):
            target_row = first_row + index * GROUP_HEIGHT + offset
            changes = {}
            if offset == 0:
                changes[f"C{target_row}"] = _encoded_date(pair.day_ahead_date, epoch, date_encodings[0])
                changes[f"J{target_row}"] = _encoded_date(pair.actual_date, epoch, date_encodings[1])
            if category != "西电":
                changes.update((f"{column}{target_row}", value) for column, value in zip(("E", "F", "G", "H"), pair.day_ahead[category]))
            changes.update((f"{column}{target_row}", value) for column, value in zip(("L", "M", "N", "O"), pair.actual[category]))
            native_rows.append(dict(source_row=template_start + offset, target_row=target_row, changes=changes))
    return native_rows


def patch_sheet_xml(
    xml_bytes: bytes,
    *,
    template_start: int,
    pairs: tuple[DailyLoadPair, ...],
    epoch,
    categories: tuple[str, ...] = CATEGORY_ORDER,
    date_encodings: tuple[str, str] = ("serial", "serial"),
) -> tuple[bytes, int, int]:
    first_row = template_start + GROUP_HEIGHT
    native = native_workbook.append_rows_xml(xml_bytes, _native_append_rows(template_start, pairs, epoch, categories, date_encodings))
    if native is not None:
        return native, first_row, first_row + (len(pairs) - 1) * GROUP_HEIGHT + 5
    xml_text = xml_bytes.decode("utf-8")
    first_row = template_start + GROUP_HEIGHT
    row_index = _build_row_index(xml_text)
    appended: list[str] = []
    for index, pair in enumerate(pairs):
        target_start = first_row + index * GROUP_HEIGHT
        appended.append(
            _build_group_rows(
                xml_text,
                template_start=template_start,
                target_start=target_start,
                pair=pair,
                epoch=epoch,
                row_index=row_index,
                categories=categories,
                date_encodings=date_encodings,
            )
        )
    if "</sheetData>" not in xml_text:
        raise RuntimeError("工作表 XML 缺少 sheetData 结束标记。")
    xml_text = xml_text.replace("</sheetData>", "".join(appended) + "</sheetData>", 1)
    last_row = first_row + (len(pairs) - 1) * GROUP_HEIGHT + 5
    dimension = re.search(r'<dimension\s+ref="([^"]+)"', xml_text)
    if dimension is None:
        raise RuntimeError("工作表 XML 缺少 dimension。")
    old_ref = dimension.group(1)
    new_ref = re.sub(r"\d+$", str(last_row), old_ref)
    xml_text = xml_text[: dimension.start(1)] + new_ref + xml_text[dimension.end(1) :]
    return xml_text.encode("utf-8"), first_row, last_row


def verify_package_preservation(original: Path, patched: Path, changed_part: str) -> None:
    if native_workbook.verify_package(original, patched, {changed_part}) is not None:
        return
    with zipfile.ZipFile(original) as source, zipfile.ZipFile(patched) as result:
        if source.namelist() != result.namelist():
            raise RuntimeError(f"XLSX 包结构发生变化：{original.name}")
        for name in source.namelist():
            if name == changed_part:
                continue
            if source.read(name) != result.read(name):
                raise RuntimeError(f"XLSX 非目标部件被改动：{original.name} / {name}")


def _write_patched_workbook(
    original: Path,
    temporary: Path,
    *,
    template_start: int,
    pairs: tuple[DailyLoadPair, ...],
    changes: dict[str, int | float] | None = None,
    categories: tuple[str, ...] = CATEGORY_ORDER,
    include_date_layout: bool = False,
) -> tuple:
    changes = changes or {}
    sheet_part = xlsx_sheet_paths(original).get(SHEET_NAME)
    if not sheet_part:
        raise RuntimeError(f"XLSX 包内未找到工作表：{SHEET_NAME}")
    snap = native_workbook.read_snapshots(original, {SHEET_NAME: [template_start]}, max_col=10)
    if snap is not None:
        epoch, formats, date_flags, td_flags = native_workbook.resolve_formats(snap)
        row_cells = {
            int(col): (val, kind, int(style))
            for col, val, kind, style in (snap.get("sheets", {}).get(SHEET_NAME, {}).get(str(template_start)) or ())
        }
        date_encodings_list = []
        date_formats_list = []
        for col in (3, 10):
            entry = row_cells.get(col)
            if entry is None:
                val, fmt = None, "General"
            else:
                val, fmt = native_workbook.decode_cell(
                    entry[0], entry[1], entry[2],
                    epoch=epoch, formats=formats, date_flags=date_flags, td_flags=td_flags,
                )
            if openpyxl.styles.numbers.is_date_format(fmt):
                enc = "serial"
            elif isinstance(val, (int, float)) and not isinstance(val, bool) and 101 <= val <= 1231:
                enc = "md"
            else:
                enc = "ymd"
            date_encodings_list.append(enc)
            date_formats_list.append(fmt)
        date_encodings = tuple(date_encodings_list)
        date_formats = tuple(date_formats_list)
    else:
        workbook = openpyxl.load_workbook(original, data_only=False, read_only=True)
        try:
            epoch = workbook.epoch
            date_cells = (workbook[SHEET_NAME][f"C{template_start}"], workbook[SHEET_NAME][f"J{template_start}"])
            date_encodings = tuple(_date_encoding(cell) for cell in date_cells)
            date_formats = tuple(cell.number_format for cell in date_cells)
        finally:
            workbook.close()
    if native_workbook.patch_package(original, temporary, {SHEET_NAME: changes},
            append={SHEET_NAME: _native_append_rows(template_start, pairs, epoch, categories, date_encodings)} if pairs else {}) is not None:
        verify_package_preservation(original, temporary, sheet_part)
        first_row = template_start + GROUP_HEIGHT if pairs else template_start
        bounds = (first_row, first_row + (len(pairs) - 1) * GROUP_HEIGHT + 5 if pairs else first_row + 5)
        return (*bounds, date_encodings, date_formats) if include_date_layout else bounds
    bounds: tuple[int, int] | None = None
    with zipfile.ZipFile(original, "r") as source, zipfile.ZipFile(temporary, "w") as output:
        output.comment = source.comment
        for info in source.infolist():
            data = source.read(info.filename)
            if info.filename == sheet_part:
                if changes:
                    row_changes = {}
                    for reference, number in changes.items():
                        row_changes.setdefault(int(re.search(r"\d+$", reference)[0]), {})[reference] = number
                    found = set()
                    def patch_row(match):
                        row = int(match[1])
                        text = match[0]
                        for reference, number in row_changes.get(row, {}).items():
                            text = _replace_numeric_cell(text, reference, number)
                            found.add(reference)
                        return text
                    text = re.sub(r'<row\b(?=[^>]*\br="(\d+)")[^>]*>.*?</row>',
                                  patch_row, data.decode("utf-8"), flags=re.DOTALL)
                    if found != set(changes):
                        raise RuntimeError("工作表缺少待补录行，停止写入。")
                    data = text.encode("utf-8")
                if pairs:
                    data, first_row, last_row = patch_sheet_xml(
                        data, template_start=template_start, pairs=pairs, epoch=epoch,
                        categories=categories,
                        date_encodings=date_encodings,
                    )
                else:
                    first_row, last_row = template_start, template_start + 5
                bounds = (first_row, last_row)
            output.writestr(info, data)
    if bounds is None:
        raise RuntimeError(f"未改动目标工作表：{SHEET_NAME}")
    verify_package_preservation(original, temporary, sheet_part)
    return (*bounds, date_encodings, date_formats) if include_date_layout else bounds


def _values_equal(actual: Any, expected: int | float) -> bool:
    if isinstance(actual, bool):
        return False
    try:
        return math.isclose(float(actual), float(expected), rel_tol=0, abs_tol=1e-7)
    except (TypeError, ValueError):
        return False


def verify_workbook(path: Path, prepared: PreparedWorkbook) -> None:
    columns = (3, 4, 5, 6, 7, 8, 10, 11, 12, 13, 14, 15)
    target_rows = set(range(prepared.first_row, prepared.first_row + len(prepared.pairs) * GROUP_HEIGHT))
    for reference, _, _ in prepared.cell_expectations:
        target_rows.add(int(re.search(r"\d+$", reference)[0]))
    snap = (
        native_workbook.read_snapshots(path, {SHEET_NAME: sorted(target_rows)}, data_only=True, max_col=15)
        if target_rows
        else None
    )
    if snap is not None:
        epoch, formats, date_flags, td_flags = native_workbook.resolve_formats(snap)
        decoded: dict[tuple[int, int], tuple[Any, str | None]] = {}
        for row_str, cells in (snap.get("sheets", {}).get(SHEET_NAME) or {}).items():
            row_num = int(row_str)
            for col, val, kind, style in cells:
                decoded[(row_num, int(col))] = native_workbook.decode_cell(
                    val, kind, int(style),
                    epoch=epoch, formats=formats, date_flags=date_flags, td_flags=td_flags,
                )
        for reference, expected, expected_format in prepared.cell_expectations:
            row_num, col_num = openpyxl.utils.cell.coordinate_to_tuple(reference)
            actual, number_format = decoded.get((row_num, col_num), (None, None))
            if not _values_equal(actual, expected) or number_format != expected_format:
                raise RuntimeError(f"历史补录数值或格式回读失败：{SHEET_NAME}!{reference}")

        def value(row, column):
            return decoded.get((row, column), (None, None))[0]

        for index, pair in enumerate(prepared.pairs):
            start = prepared.first_row + index * GROUP_HEIGHT
            day_date = _as_date(value(start, 3), epoch=epoch, reference=pair.day_ahead_date)
            actual_date = _as_date(value(start, 10), epoch=epoch, reference=pair.actual_date)
            if day_date != pair.day_ahead_date or actual_date != pair.actual_date:
                raise RuntimeError(
                    f"日期回读失败：第 {start} 行，"
                    f"日前 {day_date} / 实际 {actual_date}"
                )
            if prepared.date_number_formats is not None:
                for col_idx, column, encoding, expected_format, day in zip(
                        (3, 10), ("C", "J"), prepared.date_encodings, prepared.date_number_formats,
                        (pair.day_ahead_date, pair.actual_date)):
                    actual, number_format = decoded.get((start, col_idx), (None, None))
                    if number_format != expected_format or (encoding != "serial" and
                            actual != _encoded_date(day, epoch, encoding)):
                        raise RuntimeError(f"日期显示格式或编码回读失败：{column}{start}")
            for offset, category in enumerate(prepared.categories):
                row = start + offset
                if value(row, 4) != category or value(row, 11) != category:
                    raise RuntimeError(f"字段顺序回读失败：第 {row} 行。")
                left = tuple(value(row, column) for column in range(5, 9))
                if category == "西电":
                    if any(v not in (None, "") for v in left):
                        raise RuntimeError(f"日前西电应留空：第 {row} 行。")
                elif not all(
                    _values_equal(actual, expected)
                    for actual, expected in zip(left, pair.day_ahead[category])
                ):
                    raise RuntimeError(f"日前数值回读失败：第 {row} 行。")
                right = tuple(value(row, column) for column in range(12, 16))
                if not all(
                    _values_equal(actual, expected)
                    for actual, expected in zip(right, pair.actual[category])
                ):
                    raise RuntimeError(f"实际数值回读失败：第 {row} 行。")
    else:
        workbook = load_value_workbook(path, data_only=True, read_only=True, native_in_auto=False)
        try:
            snapshots = read_cell_snapshots(workbook, [
                (SHEET_NAME, f"{get_column_letter(column)}{row}")
                for row in range(prepared.first_row, prepared.first_row + len(prepared.pairs) * GROUP_HEIGHT)
                for column in columns
            ] + [(SHEET_NAME, reference) for reference, _, _ in prepared.cell_expectations])
            for reference, expected, expected_format in prepared.cell_expectations:
                actual, number_format = snapshots[(SHEET_NAME, reference)]
                if not _values_equal(actual, expected) or number_format != expected_format:
                    raise RuntimeError(f"历史补录数值或格式回读失败：{SHEET_NAME}!{reference}")

            def value(row, column):
                return snapshots[(SHEET_NAME, f"{get_column_letter(column)}{row}")][0]

            for index, pair in enumerate(prepared.pairs):
                start = prepared.first_row + index * GROUP_HEIGHT
                day_date = _as_date(value(start, 3), epoch=workbook.epoch, reference=pair.day_ahead_date)
                actual_date = _as_date(value(start, 10), epoch=workbook.epoch, reference=pair.actual_date)
                if day_date != pair.day_ahead_date or actual_date != pair.actual_date:
                    raise RuntimeError(
                        f"日期回读失败：第 {start} 行，"
                        f"日前 {day_date} / 实际 {actual_date}"
                    )
                if prepared.date_number_formats is not None:
                    for column, encoding, expected_format, day in zip(
                            ("C", "J"), prepared.date_encodings, prepared.date_number_formats,
                            (pair.day_ahead_date, pair.actual_date)):
                        actual, number_format = snapshots[(SHEET_NAME, f"{column}{start}")]
                        if number_format != expected_format or (encoding != "serial" and
                                actual != _encoded_date(day, workbook.epoch, encoding)):
                            raise RuntimeError(f"日期显示格式或编码回读失败：{column}{start}")
                for offset, category in enumerate(prepared.categories):
                    row = start + offset
                    if value(row, 4) != category or value(row, 11) != category:
                        raise RuntimeError(f"字段顺序回读失败：第 {row} 行。")
                    left = tuple(value(row, column) for column in range(5, 9))
                    if category == "西电":
                        if any(value not in (None, "") for value in left):
                            raise RuntimeError(f"日前西电应留空：第 {row} 行。")
                    elif not all(
                        _values_equal(actual, expected)
                        for actual, expected in zip(left, pair.day_ahead[category])
                    ):
                        raise RuntimeError(f"日前数值回读失败：第 {row} 行。")
                    right = tuple(value(row, column) for column in range(12, 16))
                    if not all(
                        _values_equal(actual, expected)
                        for actual, expected in zip(right, pair.actual[category])
                    ):
                        raise RuntimeError(f"实际数值回读失败：第 {row} 行。")
        finally:
            workbook.close()
    if prepared.preserved_cells:
        preserved_coords = {
            coordinate: openpyxl.utils.cell.coordinate_to_tuple(coordinate)
            for coordinate in prepared.preserved_cells
        }
        preserved_rows = sorted({row for row, _ in preserved_coords.values()})
        psnap = native_workbook.read_snapshots(
            path, {SHEET_NAME: preserved_rows}, data_only=False, max_col=15
        )
        if psnap is not None:
            epoch, formats, date_flags, td_flags = native_workbook.resolve_formats(psnap)
            pdecoded: dict[tuple[int, int], tuple[Any, str | None]] = {}
            pcomplex: set[tuple[int, int]] = set()
            for row_str, cells in (psnap.get("sheets", {}).get(SHEET_NAME) or {}).items():
                row_num = int(row_str)
                for col, val, kind, style in cells:
                    if kind == "f_complex":
                        pcomplex.add((row_num, int(col)))
                        continue
                    pdecoded[(row_num, int(col))] = native_workbook.decode_cell(
                        val, kind, int(style),
                        epoch=epoch, formats=formats, date_flags=date_flags, td_flags=td_flags,
                    )
            if not any(pos in pcomplex for pos in preserved_coords.values()):
                for coordinate, expected in prepared.preserved_cells.items():
                    actual_pair = pdecoded.get(preserved_coords[coordinate], (None, None))
                    if actual_pair != expected:
                        raise RuntimeError(f"已有单元格回读失败：{coordinate}")
                psnap = True
            else:
                psnap = None
        if psnap is None:
            raw = openpyxl.load_workbook(path, data_only=False, read_only=True)
            try:
                actual = read_cell_snapshots(raw, ((SHEET_NAME, coordinate) for coordinate in prepared.preserved_cells))
                for coordinate, expected in prepared.preserved_cells.items():
                    if actual[(SHEET_NAME, coordinate)] != expected:
                        raise RuntimeError(f"已有单元格回读失败：{coordinate}")
            finally:
                raw.close()


def prepare_workbook(path: Path, pairs: Iterable[DailyLoadPair], *, overwrite: bool = False,
                     groups: dict[date, WorkbookGroup] | None = None) -> PreparedWorkbook:
    original = Path(path).expanduser().resolve()
    pair_tuple = tuple(pairs)
    if not pair_tuple:
        raise ValueError("没有可写入的日期数据。")
    source_fingerprint = workbook_fingerprint(original)
    if groups is None:
        groups = _read_workbook_groups(original)
    tail = next(reversed(groups.values())).tail
    days = [pair.day_ahead_date for pair in pair_tuple]
    if days != sorted(set(days)):
        raise ValueError("待写入日期必须递增且不重复。")
    appended = tuple(pair for pair in pair_tuple if pair.day_ahead_date > tail.day_ahead_date)
    expected = tail.day_ahead_date + timedelta(days=1)
    for pair in appended:
        if pair.day_ahead_date != expected:
            raise ValueError(f"新数据必须从 {expected.isoformat()} 开始并保持日期连续。")
        expected += timedelta(days=1)
    changes, expectations, preserved_cells = {}, [], {}
    for pair in pair_tuple:
        if pair.day_ahead_date - pair.actual_date != timedelta(days=DATE_OFFSET_DAYS):
            raise ValueError("每组数据必须满足日前 D、实际 D-3。")
        if pair in appended:
            continue
        group = groups.get(pair.day_ahead_date)
        if group is None:
            raise ValueError(f"工作簿中没有日期组：{pair.day_ahead_date}")
        # 公式始终只读；非覆盖模式下已有普通数值同样保留并回读校验。
        for coordinate, snapshot in group.formulas.items():
            preserved_cells[coordinate] = snapshot
        if not overwrite:
            for coordinate, snapshot in group.cells.items():
                if snapshot[0] not in (None, ""):
                    preserved_cells[coordinate] = snapshot
        for offset, category in enumerate(group.categories):
            row = group.tail.start_row + offset
            values = dict(zip(("L", "M", "N", "O"), pair.actual[category]))
            if category != "西电":
                values.update(zip(("E", "F", "G", "H"), pair.day_ahead[category]))
            for column, value in values.items():
                reference = f"{column}{row}"
                if reference not in group.cells:
                    continue  # Existing formulas are always read-only.
                old, number_format = group.cells[reference]
                if old in (None, "") or overwrite:
                    changes[reference] = value
                    expectations.append((reference, value, number_format))
    temporary = original.with_name(f".{original.stem}.{uuid.uuid4().hex}.tmp.xlsx")
    try:
        first_row, last_row, date_encodings, date_formats = _write_patched_workbook(
            original, temporary, template_start=tail.start_row, pairs=appended, changes=changes,
            categories=groups[tail.day_ahead_date].categories, include_date_layout=True,
        )
        prepared = PreparedWorkbook(
            original, temporary, source_fingerprint, first_row, last_row, appended, tuple(expectations),
            preserved_cells=dict(preserved_cells),
            categories=groups[tail.day_ahead_date].categories,
            date_encodings=date_encodings, date_number_formats=date_formats,
        )
        verify_workbook(temporary, prepared)
        assert_workbook_unchanged(original, source_fingerprint)
        return prepared
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def commit_prepared_workbook(
    prepared: PreparedWorkbook,
    *,
    create_backup: bool = True,
) -> Path | None:
    return commit_workbooks(
        (prepared,), lambda path, item: verify_workbook(path, item),
        create_backup=create_backup,
    )[prepared.original]


@with_native_session
def update_workbook(
    workbook_path: Path,
    start_date: date | None,
    end_date: date,
    *,
    config: Config | None = None,
    create_backup: bool = True,
    overwrite: bool = True,
) -> PreparedWorkbook | None:
    original = Path(workbook_path).expanduser().resolve()
    source_fingerprint = workbook_fingerprint(original)
    groups = _read_workbook_groups(original)
    days = _pending_dates(original, start_date, end_date, overwrite=overwrite, groups=groups)
    if not days:
        log("无需更新：所选日期范围没有待补空值或新日期。")
        return None
    pairs = _collect_pending_pairs(days, config=config)
    if tuple(pair.day_ahead_date for pair in pairs) != days:
        raise RuntimeError("抓取日期与待更新日期不一致，停止写入。")
    assert_workbook_unchanged(original, source_fingerprint)
    # 与 Mac 一致：覆盖口径由 overwrite 参数决定，不再因未显式指定起始日期而降级。
    prepared = prepare_workbook(original, pairs, overwrite=overwrite, groups=groups)
    backup = commit_prepared_workbook(prepared, create_backup=create_backup)
    log(f"已更新 {prepared.original}：日前 {days[0]} 至 {days[-1]}，实际日期为日前 D-3；"
        f"历史写入 {len(prepared.cell_expectations)} 格，新增 {len(prepared.pairs)} 组。")
    if backup:
        log(f"备份：{backup}")
    return prepared


def interactive_login(config: Config | None = None) -> None:
    config = replace(config or load_config(), headless=False)
    auth = load_auth_module()
    with auth.AuthStateLock():
        with sync_playwright() as playwright:
            context = auth.launch_context(playwright, headless=False)
            try:
                if config.username and config.password and auth.try_auto_login(
                    context, config.username, config.password
                ):
                    log("自动登录成功，交易系统信息更新模块的独立登录态已保存。")
                    return
                page = context.new_page()
                page.goto(APP_URL, wait_until="domcontentloaded", timeout=60_000)
                log("请在打开的浏览器中完成登录；最长等待5分钟。")
                deadline = time.monotonic() + 5 * 60
                while time.monotonic() < deadline:
                    if auth.is_logged_in(context):
                        auth.save_auth_state(context)
                        log("登录成功，独立登录态已保存。")
                        return
                    time.sleep(2)
                raise RuntimeError("等待登录超时，请完成浏览器中的登录后重新运行任务。")
            finally:
                context.close()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="抓取现货运行日报市场负荷信息并接续更新交易系统信息收集表"
    )
    settings = FileDialogState(data_path(WORKSPACE_DIR / "core" / "file_dialog_settings.json"))
    parser.add_argument("--workbook", type=Path, default=annual_workbook("transaction_info_workbook", settings=settings))
    parser.add_argument("--start-date", help="日前开始日期；留空先补历史空值，再从表尾接续（保留已有值与公式）")
    parser.add_argument(
        "--end-date",
        default=(date.today() - timedelta(days=1)).isoformat(),
        help="日前结束日期 YYYY-MM-DD，默认昨日",
    )
    parser.add_argument("--no-backup", action="store_true", help="不保留时间戳备份")
    parser.add_argument("--skip-existing", action="store_true", help="已有非空单元格时跳过，不覆盖")
    parser.add_argument("--headed", action="store_true", help="显示抓取浏览器")
    parser.add_argument("--dry-run", action="store_true", help="只抓取并校验，不写入 Excel")
    parser.add_argument("--login", action="store_true", help="登录并保存本模块独立会话")
    args = parser.parse_args()
    try:
        config = replace(load_config(), headless=not args.headed)
        if args.login:
            interactive_login(config)
            return 0
        requested_start = validate_date(args.start_date) if args.start_date else None
        end_date = validate_date(args.end_date)
        if args.dry_run:
            days = _pending_dates(args.workbook, requested_start, end_date, overwrite=not args.skip_existing)
            pairs = _collect_pending_pairs(days, config=config)
            log(f"校验通过：{len(pairs)} 组；仅抓取校验，未写入 Excel。")
            return 0
        update_workbook(
            args.workbook,
            requested_start,
            end_date,
            config=config,
            create_backup=not args.no_backup,
            overwrite=not args.skip_existing,
        )
        return 0
    except TaskCancelled:
        raise
    except KeyboardInterrupt:
        print("已取消。", file=sys.stderr)
        return 130
    except Exception as exc:
        from shared.auth.cli_login import emit_login_error
        emit_login_error(exc)
        print(f"失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
