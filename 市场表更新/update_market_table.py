#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import re
import stat
import sys
import tempfile
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from copy import copy
from functools import wraps
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any


import openpyxl
from openpyxl.styles.numbers import is_date_format
from openpyxl.utils import get_column_letter
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright


SCRIPT_DIR = Path(__file__).resolve().parent
WORKSPACE = SCRIPT_DIR.parent
if str(WORKSPACE) not in sys.path:
    sys.path.insert(0, str(WORKSPACE))
from toolbox_task_output import record_task_output
from toolbox_dates import MARKET_DAY_AHEAD_LAG, MARKET_REALTIME_LAG, MARKET_SETTLEMENT_LAG
from toolbox_native_domain import backend_mode as _domain_backend_mode, invoke as _native_payload
from toolbox_native_excel import excel_session, native_session_ready
from toolbox_auth_loader import load_login_module
from toolbox_excel_read import read_cell_snapshots
from toolbox_workbook_commit import assert_workbook_unchanged, workbook_fingerprint
from toolbox_workbook_commit import commit_workbooks
from toolbox_storage import save_office_atomic, sync_file
from toolbox_cancellation import TaskCancelled, checkpoint
from toolbox_market_workbook import (
    save_extended_market_workbook, save_market_workbook, verify_market_row_heights,
)
import toolbox_native_workbook as native_workbook

ONLINE_SCRIPTS_DIR = WORKSPACE / "上网电量抓取"
REPORT_SCRIPTS_DIR = WORKSPACE / "每日生产经营情况汇报自动生成工具" / "scripts"
if str(ONLINE_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(ONLINE_SCRIPTS_DIR))
if str(REPORT_SCRIPTS_DIR) not in sys.path:
    sys.path.append(str(REPORT_SCRIPTS_DIR))

online_export_module = load_login_module(
    WORKSPACE,
    module_name="export_online_energy",
    state_dir=SCRIPT_DIR,
)
AuthStateLock = online_export_module.AuthStateLock
ensure_login = online_export_module.ensure_login
interactive_login = online_export_module.interactive_login
launch_context = online_export_module.launch_context
load_config = online_export_module.load_config
validate_date = online_export_module.validate_date

from fetch_load_compare import select_load_type  # noqa: E402


MARKET_SHEET_SUFFIX = "年市场情况"
COST_SHEET_SUFFIX = "年运行方式及成本"
# Names exported for existing callers using the 2026 template.
MARKET_SHEET_NAME = f"2026{MARKET_SHEET_SUFFIX}"
COST_SHEET_NAME = f"2026{COST_SHEET_SUFFIX}"
DAY_AHEAD_LOAD_START_COLUMN = "B"
DAY_AHEAD_LOAD_END_COLUMN = "U"
DAY_AHEAD_MARKET_START_COLUMN = "V"
DAY_AHEAD_MARKET_END_COLUMN = "AG"
ACTUAL_LOAD_START_COLUMN = "AH"
ACTUAL_LOAD_END_COLUMN = "BA"
REALTIME_MARKET_START_COLUMN = "BB"
REALTIME_MARKET_END_COLUMN = "BE"
GENERATION_SETTLEMENT_START_COLUMN = "BF"
GENERATION_SETTLEMENT_END_COLUMN = "BQ"
USER_SETTLEMENT_START_COLUMN = "BR"
USER_SETTLEMENT_END_COLUMN = "BX"
UNIT_COST_START_COLUMN = "N"
UNIT_COST_END_COLUMN = "X"
OPERATION_MODE_START_COLUMN = "B"
OPERATION_MODE_END_COLUMN = "M"
MAINTENANCE_CAPACITY_COLUMNS = ("AE", "AF")
SPOT_CLEARING_UNIT_COUNT_START_COLUMN = "AB"
SPOT_CLEARING_UNIT_COUNT_END_COLUMN = "AC"
DAY_AHEAD_CLEARING_UNIT_COUNT_GROUPS = (
    "DAY_AHEAD_CLEARANCE_COAL",
    "DAY_AHEAD_CLEARANCE_GAS",
)
ACTUAL_LOAD_TYPES = (
    "1",  # 统调
    "6",  # B类
    "4",  # 西电
    "2",  # A类
    "3",  # 地方电
)
DEFAULT_POINT = 96
DEFAULT_PROVINCE_AREA_ID = "044"
UNIT_COST_ORG_IDS = (
    "e4e6eb5c80731ac70180fab1ba2f0559",  # 汕头电厂
    "e4e6eb5c80731ac70180fab3532d0592",  # 海门电厂
    "e4e6eb5c80731ac70180faa7f96904eb",  # 谢岗电厂
)
UNIT_COST_PRICE_UNIT_IDS = (
    "e4e6eb5580fa3aa00180fbcb51be0016",  # 汕头#1机组
    "e4e6eb5580fa3aa00180fbcb69a40017",  # 汕头#2机组
    "e4e6eb5580fa3aa00180fbcb89040018",  # 汕头#3机组
    "e4e6eb5580fa3aa00180fbbf9e940007",  # 海门#1机组
    "e4e6eb5580fa3aa00180fbc0d3800008",  # 海门#2机组
    "e4e6eb5580fa3aa00180fbc0f8690009",  # 海门#3机组
    "e4e6eb5580fa3aa00180fbc1276a000a",  # 海门#4机组
    "e4e6eb5580fa3aa00180fbd3ff800027",  # 谢岗#1、#2机组
    "e4e6eb5580fa3aa00180fbd457c40028",  # 谢岗#3、#4机组
    "e4e3842b93f2cbd90193f6af88e70796",  # 谢岗#5、#6机组
    "e4e3842b93f2cbd90193f6b01de40797",  # 谢岗#7、#8机组
)
DAY_AHEAD_MARKET_FIELDS = (
    "generateSideDeclareAvgPrice",
    "totalGenerateSideDealEle",
    "totalCoalDealEle",
    "totalGasDealEle",
    "totalNuclearDealEle",
    "totalNewEnergyDealEle",
    "totalPowerSideDealEle",
    "generateSideAvgPrice",
    "coalDealMaxPrice",
    "coalDealAvgPrice",
    "gasDealMaxPrice",
    "gasDealAvgPrice",
)
REALTIME_MARKET_FIELDS = (
    ("generateSideDealEle", "totalGenerateSideDealEle"),
    "generateSideAvgPrice",
    "coalDealAvgPrice",
    "gasDealAvgPrice",
)
GENERATION_SETTLEMENT_FIELDS = (
    "marketUnitOnlineEle",
    "marketUnitBaseEle",
    "marketUnitBaseEleRadio",
    "marketUnitMltEle",
    "marketUnitMltEleRadio",
    "marketUnitDeviationEle",
    "marketUnitDeviationEleRadio",
    "spotPosDeviationRadio",
    "spotNegDeviationRadio",
    "marketUnitFee",
    "generateAvgPriceWithCompensate",
    "generateAvgPrice",
)
GENERATION_SETTLEMENT_PERCENT_FIELDS = {
    "marketUnitBaseEleRadio",
    "marketUnitMltEleRadio",
    "marketUnitDeviationEleRadio",
    "spotPosDeviationRadio",
    "spotNegDeviationRadio",
}
USER_SETTLEMENT_FIELDS = (
    "marketUserConsumeEle",
    "mltEle",
    "mltEleRadio",
    "spotDeviationEle",
    "spotDeviationRadio",
    "getMarketUserConsumeFee",
    "userAvePrice",
)
USER_SETTLEMENT_PERCENT_FIELDS = {
    "mltEleRadio",
    "spotDeviationRadio",
}


def log(message: str) -> None:
    print(message, flush=True)


def parse_date(value: str) -> date:
    return datetime.strptime(validate_date(value), "%Y-%m-%d").date()


def parse_cell_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d", "%Y年%m月%d日"):
            try:
                return datetime.strptime(text, fmt).date()
            except ValueError:
                continue
    return None


def date_matches(value: Any, target: date) -> bool:
    parsed = parse_cell_date(value)
    return parsed == target


def select_dated_record(records, target: date, *, label: str):
    """要求恰好一条显式带日期的来源记录，绝不推断缺失日期（与 Mac 同口径）。

    市场表的 summarize_load_type 与交易系统信息更新都走这里；Rust
    market_load_summary 保持同样的严格匹配语义。
    """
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


_FORMULA_ROW_PATTERN = re.compile(r"^=\$?A\$?(\d+)\s*([+-])\s*(\d+)$", re.IGNORECASE)
_YEAR_TITLE_PATTERN = re.compile(r"^(\d{4})年")
_MONTH_SUMMARY_PATTERN = re.compile(r"\d+月|合计|汇总|小计")


def _scan_date_rows(sheet) -> dict[int, date]:
    resolved_dates: dict[int, date] = {}
    for row, (value,) in enumerate(sheet.iter_rows(min_col=1, max_col=1, values_only=True), start=1):
        parsed = parse_cell_date(value)
        if parsed is None and isinstance(value, str):
            match = _FORMULA_ROW_PATTERN.match(value.strip())
            if match:
                ref_row = int(match.group(1))
                delta = int(match.group(3))
                if match.group(2) == "-":
                    delta = -delta
                ref_date = resolved_dates.get(ref_row)
                if ref_date is not None:
                    parsed = ref_date + timedelta(days=delta)
        if parsed is not None:
            resolved_dates[row] = parsed
    return resolved_dates


class _SheetDateIndex:
    """Per-sheet date map built once per write session (date -> rows, last row, year)."""

    def __init__(self, sheet):
        self.resolved_dates = _scan_date_rows(sheet)
        self.date_rows: dict[date, list[int]] = {}
        for row, day in self.resolved_dates.items():
            self.date_rows.setdefault(day, []).append(row)
        year_match = _YEAR_TITLE_PATTERN.match(sheet.title)
        self.year = int(year_match.group(1)) if year_match else None


def find_date_row(sheet, target: date, *, extend: bool = False) -> int:
    write_session = _active_write_session.get()
    if write_session is not None and getattr(sheet, "parent", None) is write_session.workbook:
        index = write_session.date_index(sheet)
        use_cache = True
    else:
        index = _SheetDateIndex(sheet)
        use_cache = False
    resolved_dates = index.resolved_dates
    matches = index.date_rows.get(target, [])
    if len(matches) > 1:
        raise RuntimeError(f"{sheet.title} 日期重复：{target.isoformat()}")
    if matches:
        return matches[0]
    if extend and resolved_dates:
        last_row = max(resolved_dates)
        last_date = resolved_dates[last_row]
        year = index.year
        if year is not None and target.year != year:
            raise RuntimeError(f"{sheet.title} 不支持写入 {target.year} 年，请选择对应年度模板。")
        if target > max(resolved_dates.values()) and last_date == max(resolved_dates.values()):
            if (target.month != last_date.month and any(
                isinstance(cells[0].value, str) and _MONTH_SUMMARY_PATTERN.search(cells[0].value)
                for cells in sheet.iter_rows(min_col=1, max_col=1)
            )):
                raise RuntimeError(f"{sheet.title} 跨月接续涉及月份汇总，请先补齐对应月份模板。")
            for cells in sheet.iter_rows(min_row=last_row + 1):
                if any(cell.value not in (None, "") for cell in cells):
                    raise RuntimeError(f"{sheet.title} 表尾存在汇总或其他内容，请先补齐日期模板，未执行写入。")
            final_row = last_row + (target - last_date).days
            if final_row > 1_048_576:
                raise RuntimeError(f"{sheet.title} 接续日期将超出 Excel 行数限制。")
            if any(area.min_row <= final_row and area.max_row > last_row for area in sheet.merged_cells.ranges):
                raise RuntimeError(f"{sheet.title} 接续区域存在合并单元格，请先补齐日期模板。")
            height = sheet.row_dimensions[last_row].height
            last_column = sheet.max_column
            for row in range(last_row + 1, final_row + 1):
                sheet.row_dimensions[row].height = height
                for column in range(1, last_column + 1):
                    source, cell = sheet.cell(last_row, column), sheet.cell(row, column)
                    had_style = cell.has_style
                    copy_cell_style(source, cell)
                    if use_cache and column != 1 and (had_style or cell.has_style):
                        write_session.record(cell)
                day = last_date + timedelta(days=row - last_row)
                cell = sheet.cell(row, 1, datetime.combine(day, datetime.min.time()))
                if not is_date_format(cell.number_format):
                    cell.number_format = "yyyy-mm-dd"
                if use_cache:
                    write_session.extended_row_heights.setdefault(sheet.title, {})[row] = height
                    write_session.record(cell)
            log(f"{sheet.title}：接续 {last_date + timedelta(days=1)} 至 {target} 的日期行。")
            if use_cache:
                for row in range(last_row + 1, final_row + 1):
                    day = last_date + timedelta(days=row - last_row)
                    index.resolved_dates[row] = day
                    index.date_rows.setdefault(day, []).append(row)
            return final_row
    raise RuntimeError(f"{sheet.title} 未找到日期行：{target.isoformat()}")


def workbook_permission_error(path: Path) -> RuntimeError:
    return RuntimeError(
        "无法打开 Excel 文件，Windows 拒绝了对该文件的访问（通常是被 Excel/WPS 独占打开，或文件被设为只读、被安全软件拦截）。"
        f"请关闭正在占用该文件的 Excel/WPS；若文件属性为只读请取消只读；仍失败时把文件复制到当前用户可写的目录（如桌面）后重试：{path}"
    )


def load_workbook_checked(workbook_path: Path | str, **kwargs):
    path = Path(workbook_path).expanduser()
    try:
        return openpyxl.load_workbook(path, **kwargs)
    except PermissionError as exc:
        raise workbook_permission_error(path) from exc


class WorkbookWriteSession:
    """Keep one workbook open for a complete market-table update."""

    def __init__(self, path: Path | str, *, create_backup: bool = False):
        self.path = Path(path).expanduser().resolve()
        self.workbook = None
        self.source_fingerprint = None
        self.create_backup = create_backup
        self.backup = None
        self.date_rows: dict[tuple[str, date], int] = {}
        self.expected_cells: dict[tuple[str, str], tuple[Any, str]] = {}
        self.extended_row_heights: dict[str, dict[int, float | None]] = {}
        self._sheet_date_indexes: dict[Any, _SheetDateIndex] = {}

    def date_index(self, sheet) -> _SheetDateIndex:
        index = self._sheet_date_indexes.get(sheet)
        if index is None:
            index = _SheetDateIndex(sheet)
            self._sheet_date_indexes[sheet] = index
        return index

    def get_workbook(self):
        if self.workbook is None:
            self.source_fingerprint = workbook_fingerprint(self.path)
            self.workbook = load_workbook_checked(self.path)
            assert_workbook_unchanged(self.path, self.source_fingerprint)
        return self.workbook

    def record(self, cell) -> None:
        self.expected_cells[(cell.parent.title, cell.coordinate)] = (
            cell.value,
            cell.number_format,
        )

    def commit(self) -> None:
        if self.workbook is None or not self.expected_cells:
            return
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                prefix=f".{self.path.stem}.", suffix=".xlsx", dir=self.path.parent,
                delete=False,
            ) as temporary_file:
                temporary_path = Path(temporary_file.name)
            options = {"row_heights": self.extended_row_heights} if self.extended_row_heights else {}
            if not save_market_workbook(self.workbook, self.path, temporary_path, self.expected_cells, **options):
                if self.extended_row_heights:
                    save_extended_market_workbook(self.workbook, self.path, temporary_path, self.expected_cells)
                else:
                    self.workbook.save(temporary_path)
            sync_file(temporary_path)
            os.chmod(temporary_path, stat.S_IMODE(self.path.stat().st_mode))
            def verify(path, _prepared):
                if self.extended_row_heights:
                    verify_market_row_heights(path, self.extended_row_heights)
                sheet_rows: dict[str, set[int]] = {}
                parsed_coords: dict[tuple[str, str], tuple[int, int]] = {}
                for name, coordinate in self.expected_cells:
                    r, c = openpyxl.utils.cell.coordinate_to_tuple(coordinate)
                    parsed_coords[(name, coordinate)] = (r, c)
                    sheet_rows.setdefault(name, set()).add(r)
                snap = native_workbook.read_snapshots(path, sheet_rows, data_only=False)
                if snap is not None:
                    epoch, formats, date_flags, td_flags = native_workbook.resolve_formats(snap)
                    decoded: dict[tuple[str, int, int], tuple[Any, str | None]] = {}
                    complex_cells: set[tuple[str, int, int]] = set()
                    for sname, rows_map in (snap.get("sheets") or {}).items():
                        for row_str, cells in rows_map.items():
                            row_num = int(row_str)
                            for col, val, kind, style in cells:
                                if kind == "f_complex":
                                    complex_cells.add((sname, row_num, int(col)))
                                    continue
                                decoded[(sname, row_num, int(col))] = native_workbook.decode_cell(
                                    val, kind, int(style),
                                    epoch=epoch, formats=formats, date_flags=date_flags, td_flags=td_flags,
                                )
                    if not any(
                        (sheet_name, *parsed_coords[(sheet_name, coordinate)]) in complex_cells
                        for sheet_name, coordinate in self.expected_cells
                    ):
                        for (sheet_name, coordinate), expected in self.expected_cells.items():
                            r, c = parsed_coords[(sheet_name, coordinate)]
                            actual = decoded.get((sheet_name, r, c), (None, None))
                            if actual[0] != expected[0] or (
                                (expected[0] is not None or expected[1] != "General") and actual[1] != expected[1]
                            ):
                                raise RuntimeError(f"市场表保存后回读不一致：{sheet_name}!{coordinate}")
                        return
                from toolbox_workbook_inspection import load_inspection_pair, UnsupportedInspection
                requests = {}
                for name, coordinate in self.expected_cells:
                    requests.setdefault(name, set()).add(parsed_coords[(name, coordinate)])
                columns = sorted({column for cells in requests.values() for _, column in cells})
                try:
                    saved, _ = load_inspection_pair(path, columns=columns, target_columns=columns,
                        sheet_filter=lambda name: name in requests, requests=requests, capture_cache=False)
                except UnsupportedInspection:
                    saved = load_workbook_checked(path, read_only=True, data_only=False)
                try:
                    actual_cells = read_cell_snapshots(saved, self.expected_cells)
                    for (sheet_name, coordinate), expected in self.expected_cells.items():
                        actual = actual_cells[(sheet_name, coordinate)]
                        if actual[0] != expected[0] or (
                            (expected[0] is not None or expected[1] != "General") and actual[1] != expected[1]
                        ):
                            raise RuntimeError(f"市场表保存后回读不一致：{sheet_name}!{coordinate}")
                finally:
                    saved.close()
            verify(temporary_path, None)
            from types import SimpleNamespace
            prepared = SimpleNamespace(original=self.path, temporary=temporary_path,
                                       source_fingerprint=self.source_fingerprint)
            self.backup = commit_workbooks((prepared,), verify, create_backup=self.create_backup)[self.path]
            self.source_fingerprint = workbook_fingerprint(self.path)
            self.expected_cells.clear()
            self.extended_row_heights.clear()
            if self.backup is not None:
                self.create_backup = False
        except PermissionError as exc:
            raise workbook_permission_error(self.path) from exc
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)


_active_write_session: ContextVar[WorkbookWriteSession | None] = ContextVar(
    "market_table_write_session", default=None
)


@contextmanager
def workbook_write_session(path: Path | str, *, create_backup: bool = False, dry_run: bool = False):
    session = WorkbookWriteSession(path, create_backup=create_backup)
    token = _active_write_session.set(session)
    try:
        with excel_session():
            yield session
            if not dry_run:
                session.commit()
    finally:
        _active_write_session.reset(token)
        if session.workbook is not None:
            session.workbook.close()


def active_session_for(path: Path | str) -> WorkbookWriteSession | None:
    session = _active_write_session.get()
    if session is not None and session.path == Path(path).expanduser().resolve():
        return session
    return None


def workbook_for_write(path: Path):
    session = active_session_for(path)
    return session.get_workbook() if session is not None else load_workbook_checked(path)


def record_written_cell(path: Path, cell) -> None:
    session = active_session_for(path)
    if session is not None:
        session.record(cell)


def save_written_workbook(path: Path, workbook) -> None:
    if active_session_for(path) is None:
        save_office_atomic(workbook, path)


def ensure_workbook_accessible(workbook_path: Path | str, *, years: range = range(0),
                               market_years: range | None = None, cost_reference: date | None = None) -> None:
    validate_workbook_headers(workbook_path, years, market_years=market_years, cost_reference=cost_reference)


def _column_headers(sheet, max_col: int) -> dict[str, str]:
    headers = {get_column_letter(i): "" for i in range(1, max_col + 1)}
    for values in sheet.iter_rows(max_row=16, max_col=max_col, values_only=True):
        if isinstance(values[0], (date, datetime, int, float)):
            break
        for column, value in zip(headers, values):
            if isinstance(value, str):
                headers[column] += re.sub(r"\s+", "", value)
    return headers


def _maintenance_capacity_column(sheet, headers: dict[str, str]) -> str:
    matches = [col for col in MAINTENANCE_CAPACITY_COLUMNS if "检修容量" in headers[col]]
    if len(matches) != 1:
        raise RuntimeError(f"市场表列头不符：{sheet.title} 的 AE、AF 列中应有且仅有一列包含检修容量。")
    return matches[0]


def _column_headers_from_native(rows_map: dict[str, list], max_col: int, *, epoch, formats, date_flags, td_flags) -> dict[str, str]:
    headers = {get_column_letter(i): "" for i in range(1, max_col + 1)}
    for row_num in range(1, 17):
        raw_cells = rows_map.get(str(row_num)) or ()
        row_vals: dict[int, Any] = {}
        for col, val, kind, style in raw_cells:
            col_int = int(col)
            if col_int <= max_col:
                decoded, _ = native_workbook.decode_cell(
                    val, kind, int(style),
                    epoch=epoch, formats=formats, date_flags=date_flags, td_flags=td_flags,
                )
                row_vals[col_int] = decoded
        if isinstance(row_vals.get(1), (date, datetime, int, float)):
            break
        for col_int, value in row_vals.items():
            if isinstance(value, str):
                headers[get_column_letter(col_int)] += re.sub(r"\s+", "", value)
    return headers


def validate_workbook_headers(workbook_path: Path | str, years: range, *,
                              market_years: range | None = None, cost_reference: date | None = None) -> None:
    market_years = years if market_years is None else market_years
    sheet_rules = (
        (market_years, MARKET_SHEET_SUFFIX, {
            "B": ("日前", "统调负荷"), "V": ("发电侧申报均价", "日前市场"),
            "AH": ("实际", "统调负荷"), "BB": ("实时市场", "发电侧成交电量"),
            "BF": ("发电侧结算", "市场机组上网电量"),
            "BR": ("用电侧结算", "市场用户用电量", "市场用户总用电量"),
        }),
        (years, COST_SHEET_SUFFIX, {
            "B": ("机组运行方式", "汕头"), "N": ("单位变动成本", "单位成本", "火电成本"),
            "AA": ("在线机组数", "总台数"), "AB": ("燃煤", "煤机"), "AC": ("燃气", "气机"),
        }),
    )
    if cost_reference is None and (_domain_backend_mode() == "rust" or native_session_ready()):
        path = Path(workbook_path).expanduser()
        try:
            with open(path, "rb"):
                pass
        except PermissionError as exc:
            raise workbook_permission_error(path) from exc
        paths = native_workbook.sheet_paths(path)
        if paths is not None:
            sheetnames = list(paths.keys())
            wanted_sheets: dict[str, list[int]] = {}
            for sheet_years, suffix, _ in sheet_rules:
                for year in sheet_years:
                    name = f"{year}{suffix}"
                    if name not in paths:
                        raise RuntimeError(f"Excel 中未找到工作表：{name}；实际工作表：{'、'.join(sheetnames)}")
                    wanted_sheets[name] = list(range(1, 17))
            if not wanted_sheets:
                return
            snap = native_workbook.read_snapshots(path, wanted_sheets, max_col=76)
            if snap is not None:
                epoch, formats, date_flags, td_flags = native_workbook.resolve_formats(snap)
                sheets_data = snap.get("sheets") or {}
                for sheet_years, suffix, checks in sheet_rules:
                    max_col = 76 if suffix == MARKET_SHEET_SUFFIX else 32
                    for year in sheet_years:
                        name = f"{year}{suffix}"
                        headers = _column_headers_from_native(
                            sheets_data.get(name) or {}, max_col,
                            epoch=epoch, formats=formats, date_flags=date_flags, td_flags=td_flags,
                        )
                        for column, keywords in checks.items():
                            if not any(keyword in headers[column] for keyword in keywords):
                                raise RuntimeError(f"市场表列头不符：{name} 的 {column} 列应含 {' / '.join(keywords)}，请检查模板是否发生列偏移。")
                        if suffix == COST_SHEET_SUFFIX:
                            matches = [col for col in MAINTENANCE_CAPACITY_COLUMNS if "检修容量" in headers[col]]
                            if len(matches) != 1:
                                raise RuntimeError(f"市场表列头不符：{name} 的 AE、AF 列中应有且仅有一列包含检修容量。")
                return
    workbook = load_workbook_checked(workbook_path, read_only=True, data_only=False)
    try:
        if cost_reference is not None:
            current_cost = require_worksheet(workbook, f"{years.start}{COST_SHEET_SUFFIX}")
            if cost_reference not in _SheetDateIndex(current_cost).date_rows:
                previous_cost = require_worksheet(workbook, f"{cost_reference.year}{COST_SHEET_SUFFIX}")
                find_date_row(previous_cost, cost_reference)
        for sheet_years, suffix, checks in sheet_rules:
            for year in sheet_years:
                sheet = require_worksheet(workbook, f"{year}{suffix}")
                headers = _column_headers(sheet, 76 if suffix == MARKET_SHEET_SUFFIX else 32)
                for column, keywords in checks.items():
                    if not any(keyword in headers[column] for keyword in keywords):
                        raise RuntimeError(f"市场表列头不符：{sheet.title} 的 {column} 列应含 {' / '.join(keywords)}，请检查模板是否发生列偏移。")
                if suffix == COST_SHEET_SUFFIX:
                    _maintenance_capacity_column(sheet, headers)
    finally:
        workbook.close()


def require_worksheet(workbook, name: str):
    if name not in workbook.sheetnames:
        raise RuntimeError(f"Excel 中未找到工作表：{name}；实际工作表：{'、'.join(workbook.sheetnames)}")
    return workbook[name]


def find_date_row_in_workbook(
    workbook_path: Path,
    target: date,
    sheet_name: str | None = None,
) -> int:
    if sheet_name is None:
        sheet_name = f"{target.year}{MARKET_SHEET_SUFFIX}"
    session = active_session_for(workbook_path)
    if session is not None:
        workbook = session.get_workbook()
        sheet = require_worksheet(workbook, sheet_name)
        key = (sheet_name, target)
        if key not in session.date_rows:
            session.date_rows[key] = find_date_row(sheet, target, extend=True)
        return session.date_rows[key]
    workbook = load_workbook_checked(workbook_path, read_only=True, data_only=False)
    try:
        return find_date_row(require_worksheet(workbook, sheet_name), target)
    finally:
        workbook.close()


def actual_load_range(row: int) -> str:
    return f"{ACTUAL_LOAD_START_COLUMN}{row}:{ACTUAL_LOAD_END_COLUMN}{row}"


def day_ahead_load_range(row: int) -> str:
    return f"{DAY_AHEAD_LOAD_START_COLUMN}{row}:{DAY_AHEAD_LOAD_END_COLUMN}{row}"


def day_ahead_market_range(row: int) -> str:
    return f"{DAY_AHEAD_MARKET_START_COLUMN}{row}:{DAY_AHEAD_MARKET_END_COLUMN}{row}"


def realtime_market_range(row: int) -> str:
    return f"{REALTIME_MARKET_START_COLUMN}{row}:{REALTIME_MARKET_END_COLUMN}{row}"


def generation_settlement_range(row: int) -> str:
    return f"{GENERATION_SETTLEMENT_START_COLUMN}{row}:{GENERATION_SETTLEMENT_END_COLUMN}{row}"


def user_settlement_range(row: int) -> str:
    return f"{USER_SETTLEMENT_START_COLUMN}{row}:{USER_SETTLEMENT_END_COLUMN}{row}"


def unit_cost_price_range(row: int) -> str:
    return f"{UNIT_COST_START_COLUMN}{row}:{UNIT_COST_END_COLUMN}{row}"


def operation_mode_range(row: int) -> str:
    return f"{OPERATION_MODE_START_COLUMN}{row}:{OPERATION_MODE_END_COLUMN}{row}"


def actual_load_source_date(base_date: date) -> date:
    return base_date - timedelta(days=MARKET_REALTIME_LAG)


def day_ahead_market_source_date(base_date: date) -> date:
    return base_date - timedelta(days=MARKET_DAY_AHEAD_LAG)


def realtime_market_source_date(base_date: date) -> date:
    return base_date - timedelta(days=MARKET_REALTIME_LAG)


def generation_settlement_source_date(base_date: date) -> date:
    return base_date - timedelta(days=MARKET_SETTLEMENT_LAG)


def user_settlement_source_date(base_date: date) -> date:
    return base_date - timedelta(days=MARKET_SETTLEMENT_LAG)


def normalize_number(value: float) -> int | float:
    rounded = round(float(value), 4)
    if rounded.is_integer():
        return int(rounded)
    return rounded


def normalize_report_number(value: Any, *, convert_percent: bool = False) -> int | float:
    if convert_percent:
        if isinstance(value, str):
            text = value.strip()
            if text.endswith("%"):
                value = text[:-1].strip()
        return normalize_number(float(value) / 100)
    if isinstance(value, str):
        text = value.strip()
    return normalize_number(value)


def find_style_source_row(sheet, run_date: date, target_row: int) -> int | None:
    if run_date.day != 1:
        return target_row - 1 if target_row > 1 else None
    # 月初前一行可能是月份汇总行，必须按日期查找上月最后一天。
    previous_date = run_date - timedelta(days=1)
    try:
        return find_date_row(sheet, previous_date)
    except RuntimeError:
        log(f"{sheet.title} 未找到 {previous_date.isoformat()} 的格式来源，保留目标单元格原格式。")
        return None


def copy_cell_style(source, target) -> None:
    if source.has_style:
        target._style = copy(source._style)
    if source.number_format:
        target.number_format = source.number_format
    if source.font:
        target.font = copy(source.font)
    if source.fill:
        target.fill = copy(source.fill)
    if source.border:
        target.border = copy(source.border)
    if source.alignment:
        target.alignment = copy(source.alignment)
    if source.protection:
        target.protection = copy(source.protection)


def copy_numeric_cell_style(source, target) -> None:
    original_number_format = target.number_format
    copy_cell_style(source, target)
    if is_date_format(target.number_format):
        target.number_format = (
            original_number_format
            if not is_date_format(original_number_format)
            else "General"
        )


def cell_is_non_empty(cell) -> bool:
    return cell.value not in (None, "")


def cell_holds_formula(cell) -> bool:
    """覆盖非空也不改写公式：只换 <v> 会让公式结果与公式体不一致。"""
    value = cell.value
    if cell.data_type == "f" or (isinstance(value, str) and value.startswith("=")):
        return True
    # Spill cells belong to the array formula even when their cached value is numeric.
    from openpyxl.worksheet.cell_range import CellRange
    return any(cell.coordinate in CellRange(reference)
               for reference in cell.parent.array_formulae.values())


def write_count_text(summary: dict[str, Any]) -> str:
    count = summary.get("count")
    if count is None:
        return "未知个数"
    skipped = summary.get("skipped", 0)
    if skipped:
        return f"{count} 个数，跳过 {skipped} 个非空单元格"
    return f"{count} 个数"


def summarize_load_type(
    dataset: dict[str, Any],
    load_type: str,
    run_date: date,
    period_list_key: str,
    label: str,
) -> list[int | float]:
    result = _native_payload("market_payload", "market_load_summary", {"dataset": dataset, "load_type": load_type, "date": run_date.isoformat(), "period_key": period_list_key, "label": label})
    if result is not None:
        if isinstance(result, dict) and "unavailable" in result:
            raise RuntimeError(result["unavailable"])
        return result
    series = select_load_type(dataset, load_type)
    periods = series.get(period_list_key) or []
    if not periods:
        raise RuntimeError(
            f"{run_date.isoformat()} loadType={load_type} 没有返回{label}数据"
        )
    # 与 Mac 一致：要求恰好一条日期等于运行日的记录，绝不推断缺失日期。
    summary = select_dated_record(periods, run_date, label=f"loadType={load_type} {label}")
    fields = ("max", "min", "avg", "sum")
    if any(summary.get(field) in (None, "") for field in fields):
        raise RuntimeError(
            f"{run_date.isoformat()} loadType={load_type} 没有返回{label}数据"
        )
    return [
        normalize_number(summary["max"]),
        normalize_number(summary["min"]),
        normalize_number(summary["avg"]),
        normalize_number(summary["sum"]),
    ]


def summarize_actual_load_type(
    dataset: dict[str, Any],
    load_type: str,
    run_date: date,
) -> list[int | float]:
    return summarize_load_type(
        dataset,
        load_type,
        run_date,
        "actualPeriodList",
        "实际运行",
    )


def summarize_day_ahead_load_type(
    dataset: dict[str, Any],
    load_type: str,
    run_date: date,
) -> list[int | float]:
    return summarize_load_type(
        dataset,
        load_type,
        run_date,
        "forecastPeriodList",
        "日前",
    )


_DEFAULT_SUMMARIZE_LOAD_TYPE = summarize_load_type


def extract_actual_load_values(
    dataset: dict[str, Any],
    run_date: date,
) -> list[int | float]:
    if summarize_load_type is _DEFAULT_SUMMARIZE_LOAD_TYPE:
        result = _native_payload("market_payload", "market_load_batch", {
            "dataset": dataset,
            "load_types": list(ACTUAL_LOAD_TYPES),
            "date": run_date.isoformat(),
            "period_key": "actualPeriodList",
            "label": "实际运行",
        })
        if result is not None:
            if isinstance(result, dict) and "unavailable" in result:
                raise RuntimeError(result["unavailable"])
            if len(result) != 20:
                raise RuntimeError(f"市场负荷信息应为 20 个数，实际得到 {len(result)} 个")
            return result
    values: list[int | float] = []
    for load_type in ACTUAL_LOAD_TYPES:
        values.extend(summarize_actual_load_type(dataset, load_type, run_date))
    if len(values) != 20:
        raise RuntimeError(f"市场负荷信息应为 20 个数，实际得到 {len(values)} 个")
    return values


def extract_day_ahead_load_values(
    dataset: dict[str, Any],
    run_date: date,
) -> list[int | float]:
    if summarize_load_type is _DEFAULT_SUMMARIZE_LOAD_TYPE:
        result = _native_payload("market_payload", "market_load_batch", {
            "dataset": dataset,
            "load_types": list(ACTUAL_LOAD_TYPES),
            "date": run_date.isoformat(),
            "period_key": "forecastPeriodList",
            "label": "日前",
        })
        if result is not None:
            if isinstance(result, dict) and "unavailable" in result:
                raise RuntimeError(result["unavailable"])
            if len(result) != 20:
                raise RuntimeError(f"日前市场负荷信息应为 20 个数，实际得到 {len(result)} 个")
            return result
    values: list[int | float] = []
    for load_type in ACTUAL_LOAD_TYPES:
        values.extend(summarize_day_ahead_load_type(dataset, load_type, run_date))
    if len(values) != 20:
        raise RuntimeError(f"日前市场负荷信息应为 20 个数，实际得到 {len(values)} 个")
    return values


def fetch_actual_load_values(
    context,
    run_date: date,
    *,
    province_area_id: str = DEFAULT_PROVINCE_AREA_ID,
) -> list[int | float]:
    response = context.request.get(
        f"{online_export_module.BASE_URL}/gdfire/api/data/net/load",
        params={
            "startDate": run_date.isoformat(),
            "endDate": run_date.isoformat(),
            "provinceAreaId": province_area_id,
            "timeSegment": 2,
        },
        timeout=30000,
    )
    dataset = online_export_module.parse_json_response(
        response,
        f"读取市场负荷信息 {run_date.isoformat()}",
    )
    return extract_actual_load_values(dataset, run_date)


def fetch_day_ahead_load_values(
    context,
    run_date: date,
    *,
    province_area_id: str = DEFAULT_PROVINCE_AREA_ID,
) -> list[int | float]:
    response = context.request.get(
        f"{online_export_module.BASE_URL}/gdfire/api/data/net/load",
        params={
            "startDate": run_date.isoformat(),
            "endDate": run_date.isoformat(),
            "type": 1,
            "provinceAreaId": province_area_id,
            "timeSegment": 2,
        },
        timeout=30000,
    )
    dataset = online_export_module.parse_json_response(
        response,
        f"读取日前市场负荷信息 {run_date.isoformat()}",
    )
    return extract_day_ahead_load_values(dataset, run_date)


def extract_day_ahead_market_values(
    payload: list[dict[str, Any]],
    run_date: date,
) -> list[int | float]:
    return extract_report_market_values(
        payload,
        run_date,
        fields=DAY_AHEAD_MARKET_FIELDS,
        expected_count=12,
        label="日前市场",
    )


def extract_realtime_market_values(
    payload: list[dict[str, Any]],
    run_date: date,
) -> list[int | float]:
    return extract_report_market_values(
        payload,
        run_date,
        fields=REALTIME_MARKET_FIELDS,
        expected_count=4,
        label="实时市场",
    )


def extract_generation_settlement_values(
    payload: list[dict[str, Any]],
    run_date: date,
) -> list[int | float]:
    return extract_report_market_values(
        payload,
        run_date,
        fields=GENERATION_SETTLEMENT_FIELDS,
        expected_count=12,
        label="发电侧结算",
        percent_fields=GENERATION_SETTLEMENT_PERCENT_FIELDS,
    )


def extract_user_settlement_values(
    payload: list[dict[str, Any]],
    run_date: date,
) -> list[int | float]:
    return extract_report_market_values(
        payload,
        run_date,
        fields=USER_SETTLEMENT_FIELDS,
        expected_count=7,
        label="用电侧结算",
        percent_fields=USER_SETTLEMENT_PERCENT_FIELDS,
    )


def extract_report_market_values(
    payload: list[dict[str, Any]],
    run_date: date,
    *,
    fields: tuple[Any, ...],
    expected_count: int,
    label: str,
    percent_fields: set[str] | None = None,
) -> list[int | float]:
    result = _native_payload("market_payload", "report_values", {"payload": payload, "date": run_date.isoformat(), "fields": list(fields), "expected_count": expected_count, "label": label, "percent_fields": list(percent_fields or ())})
    if result is not None:
        return result
    rows = [row for row in payload if date_matches(row.get("date"), run_date)]
    if not rows:
        raise RuntimeError(f"{label}没有返回日期 {run_date.isoformat()} 的数据")

    info = rows[0].get("info") or {}
    values: list[int | float] = []
    percent_fields = percent_fields or set()
    for field in fields:
        field_names = field if isinstance(field, tuple) else (field,)
        value = next(
            (
                info.get(field_name)
                for field_name in field_names
                if info.get(field_name) not in (None, "")
            ),
            None,
        )
        if value in (None, ""):
            raise RuntimeError(f"{label}缺少字段：{'/'.join(field_names)}")
        values.append(
            normalize_report_number(
                value,
                convert_percent=any(field_name in percent_fields for field_name in field_names),
            )
        )

    if len(values) != expected_count:
        raise RuntimeError(f"{label}应为 {expected_count} 个数，实际得到 {len(values)} 个")
    return values


def fetch_day_ahead_market_values(
    context,
    run_date: date,
) -> list[int | float]:
    response = context.request.get(
        f"{online_export_module.BASE_URL}/gdfire/api/pub/data/report",
        params={
            "startDate": run_date.isoformat(),
            "endDate": run_date.isoformat(),
            "type": 1,
        },
        timeout=30000,
    )
    payload = online_export_module.parse_json_response(
        response,
        f"读取日前市场 {run_date.isoformat()}",
    )
    return extract_day_ahead_market_values(payload.get("data") or [], run_date)


def fetch_realtime_market_values(
    context,
    run_date: date,
) -> list[int | float]:
    response = context.request.get(
        f"{online_export_module.BASE_URL}/gdfire/api/pub/data/report",
        params={
            "startDate": run_date.isoformat(),
            "endDate": run_date.isoformat(),
            "type": 2,
        },
        timeout=30000,
    )
    payload = online_export_module.parse_json_response(
        response,
        f"读取实时市场 {run_date.isoformat()}",
    )
    return extract_realtime_market_values(payload.get("data") or [], run_date)


def fetch_generation_settlement_values(
    context,
    run_date: date,
) -> list[int | float]:
    response = context.request.get(
        f"{online_export_module.BASE_URL}/gdfire/api/pub/data/report",
        params={
            "startDate": run_date.isoformat(),
            "endDate": run_date.isoformat(),
            "type": 3,
        },
        timeout=30000,
    )
    payload = online_export_module.parse_json_response(
        response,
        f"读取发电侧结算 {run_date.isoformat()}",
    )
    return extract_generation_settlement_values(payload.get("data") or [], run_date)


def fetch_user_settlement_values(
    context,
    run_date: date,
) -> list[int | float]:
    response = context.request.get(
        f"{online_export_module.BASE_URL}/gdfire/api/pub/data/report",
        params={
            "startDate": run_date.isoformat(),
            "endDate": run_date.isoformat(),
            "type": 4,
        },
        timeout=30000,
    )
    payload = online_export_module.parse_json_response(
        response,
        f"读取用电侧结算 {run_date.isoformat()}",
    )
    return extract_user_settlement_values(payload.get("data") or [], run_date)


def extract_market_board_online_unit_values(
    payload: dict[str, Any],
    run_date: date,
) -> list[int | float]:
    result = _native_payload("market_payload", "board_values", {"payload": payload, "date": run_date.isoformat()})
    if result is not None:
        return result
    rows = [
        row
        for row in payload.get("dataApplyConfigDOList") or []
        if date_matches(row.get("date"), run_date)
        and str(row.get("dataType")) == "1"
    ]
    if not rows:
        raise RuntimeError(
            f"市场行情看板没有返回日期 {run_date.isoformat()} 的日前在线机组数据"
        )

    row = rows[0]
    values = []
    for field, label in (
        ("onlineUnit", "在线机组数"),
        ("overHaulCapacity", "省内机组预测检修容量"),
    ):
        value = row.get(field)
        if value in (None, ""):
            raise RuntimeError(f"市场行情看板缺少{label}：{field}")
        values.append(normalize_report_number(value))
    return values


def fetch_market_board_online_unit_values(
    context,
    run_date: date,
) -> list[int | float]:
    response = context.request.get(
        f"{online_export_module.BASE_URL}/gdfire/api/spot/market/info",
        params={
            "provinceAreaId": DEFAULT_PROVINCE_AREA_ID,
            "provinceId": DEFAULT_PROVINCE_AREA_ID.lstrip("0"),
            "timeSegment": 2,
            "startDate": run_date.isoformat(),
            "endDate": run_date.isoformat(),
        },
        timeout=30000,
    )
    payload = online_export_module.parse_json_response(
        response,
        f"读取市场行情看板在线机组数与检修容量 {run_date.isoformat()}",
    )
    return extract_market_board_online_unit_values(payload.get("data") or {}, run_date)


def extract_spot_clearing_unit_count_values(
    payload: list[dict[str, Any]],
    run_date: date,
) -> list[int | float]:
    result = _native_payload("market_payload", "clearing_counts", {"payload": payload, "date": run_date.isoformat()})
    if result is not None:
        return result
    rows_by_group = {
        str(row.get("dataItemGroup")): row
        for row in payload
        if date_matches(row.get("date"), run_date)
        and str(row.get("dataType")) == "1"
    }

    coal_row = rows_by_group.get(DAY_AHEAD_CLEARING_UNIT_COUNT_GROUPS[0])
    gas_row = rows_by_group.get(DAY_AHEAD_CLEARING_UNIT_COUNT_GROUPS[1])
    if coal_row is None:
        raise RuntimeError(f"现货分时分类型出清电量缺少 {run_date.isoformat()} 日前燃煤数据")
    if gas_row is None:
        raise RuntimeError(f"现货分时分类型出清电量缺少 {run_date.isoformat()} 日前燃气数据")

    coal_counts = coal_row.get("unitCount") or []
    if len(coal_counts) < 24 or coal_counts[23] in (None, ""):
        raise RuntimeError("现货分时分类型出清电量日前燃煤缺少 23:00 开机台数")

    gas_counts = [
        normalize_report_number(value)
        for value in (gas_row.get("unitCount") or [])
        if value not in (None, "")
    ]
    if not gas_counts:
        raise RuntimeError("现货分时分类型出清电量日前燃气缺少开机台数")

    return [
        normalize_report_number(coal_counts[23]),
        normalize_number(max(gas_counts)),
    ]


def fetch_spot_clearing_unit_count_values(
    context,
    run_date: date,
) -> list[int | float]:
    response = context.request.post(
        f"{online_export_module.BASE_URL}/gdfire/api/spot/clear/timeType/data/list",
        data={
            "provinceAreaId": DEFAULT_PROVINCE_AREA_ID,
            "spotClearEleGroupList": list(DAY_AHEAD_CLEARING_UNIT_COUNT_GROUPS),
            "startDate": run_date.isoformat(),
            "endDate": run_date.isoformat(),
        },
        timeout=30000,
    )
    payload = online_export_module.parse_json_response(
        response,
        f"读取现货分时分类型出清电量日前燃煤和燃气 {run_date.isoformat()}",
    )
    return extract_spot_clearing_unit_count_values(payload.get("data") or [], run_date)


def extract_unit_cost_price_values(payload: list[dict[str, Any]]) -> list[int | float]:
    result = _native_payload("market_payload", "cost_values", {"payload": payload, "unit_ids": list(UNIT_COST_PRICE_UNIT_IDS)})
    if result is not None:
        return result
    rows_by_unit_id: dict[str, dict[str, Any]] = {}
    for org_item in payload:
        for row in org_item.get("unitCostInfoDTOList") or []:
            unit_id = row.get("unitId")
            if unit_id:
                rows_by_unit_id[str(unit_id)] = row

    values: list[int | float] = []
    for unit_id in UNIT_COST_PRICE_UNIT_IDS:
        row = rows_by_unit_id.get(unit_id)
        if row is None:
            raise RuntimeError(f"机组成本信息未找到机组 ID：{unit_id}")
        value = row.get("priceOfDyCost")
        if value in (None, ""):
            raise RuntimeError(f"机组成本信息缺少单位变动成本对应电价：{unit_id}")
        values.append(normalize_number(value))

    if len(values) != 11:
        raise RuntimeError(f"单位变动成本对应电价应为 11 个数，实际得到 {len(values)} 个")
    return values


def fetch_unit_cost_price_values(
    context,
    run_date: date,
) -> list[int | float]:
    response = context.request.get(
        f"{online_export_module.BASE_URL}/gdgroup/fire/api/data/personal/approve/report/data",
        params={
            "runDate": run_date.isoformat(),
            "orgIds": ",".join(UNIT_COST_ORG_IDS),
        },
        timeout=30000,
    )
    payload = online_export_module.parse_json_response(
        response,
        f"读取机组成本信息 {run_date.isoformat()}",
    )
    return extract_unit_cost_price_values(payload.get("data") or [])


def write_actual_load_values(
    workbook_path: Path | str,
    run_date: date,
    values: list[int | float],
    *,
    overwrite: bool = False,
) -> dict[str, Any]:
    return write_market_load_values(
        workbook_path,
        run_date,
        values,
        start_column=ACTUAL_LOAD_START_COLUMN,
        label="市场负荷",
        overwrite=overwrite,
    )


def write_day_ahead_load_values(
    workbook_path: Path | str,
    run_date: date,
    values: list[int | float],
    *,
    overwrite: bool = False,
) -> dict[str, Any]:
    return write_market_load_values(
        workbook_path,
        run_date,
        values,
        start_column=DAY_AHEAD_LOAD_START_COLUMN,
        label="日前市场负荷",
        overwrite=overwrite,
    )


def write_day_ahead_market_values(
    workbook_path: Path | str,
    run_date: date,
    values: list[int | float],
    *,
    overwrite: bool = False,
) -> dict[str, Any]:
    return write_market_row_values(
        workbook_path,
        run_date,
        values,
        start_column=DAY_AHEAD_MARKET_START_COLUMN,
        expected_count=12,
        label="日前市场",
        overwrite=overwrite,
    )


def write_realtime_market_values(
    workbook_path: Path | str,
    run_date: date,
    values: list[int | float],
    *,
    overwrite: bool = False,
) -> dict[str, Any]:
    return write_market_row_values(
        workbook_path,
        run_date,
        values,
        start_column=REALTIME_MARKET_START_COLUMN,
        expected_count=4,
        label="实时市场",
        overwrite=overwrite,
    )


def write_generation_settlement_values(
    workbook_path: Path | str,
    run_date: date,
    values: list[int | float],
    *,
    overwrite: bool = True,
) -> dict[str, Any]:
    return write_market_row_values(
        workbook_path,
        run_date,
        values,
        start_column=GENERATION_SETTLEMENT_START_COLUMN,
        expected_count=12,
        label="发电侧结算",
        overwrite=overwrite,
    )


def write_user_settlement_values(
    workbook_path: Path | str,
    run_date: date,
    values: list[int | float],
    *,
    overwrite: bool = True,
) -> dict[str, Any]:
    return write_market_row_values(
        workbook_path,
        run_date,
        values,
        start_column=USER_SETTLEMENT_START_COLUMN,
        expected_count=7,
        label="用电侧结算",
        overwrite=overwrite,
    )


def write_market_load_values(
    workbook_path: Path | str,
    run_date: date,
    values: list[int | float],
    *,
    start_column: str,
    label: str,
    overwrite: bool = False,
) -> dict[str, Any]:
    return write_market_row_values(
        workbook_path,
        run_date,
        values,
        start_column=start_column,
        expected_count=20,
        label=label,
        overwrite=overwrite,
    )


def _market_write(function):
    @wraps(function)
    def write(workbook_path, *args, **kwargs):
        if active_session_for(workbook_path) is not None:
            return function(workbook_path, *args, **kwargs)
        with workbook_write_session(workbook_path):
            return function(workbook_path, *args, **kwargs)
    return write


@_market_write
def write_market_row_values(
    workbook_path: Path | str,
    run_date: date,
    values: list[int | float],
    *,
    start_column: str,
    expected_count: int,
    label: str,
    overwrite: bool = False,
) -> dict[str, Any]:
    if len(values) != expected_count:
        raise ValueError(f"需要写入 {expected_count} 个{label}数值，实际收到 {len(values)} 个")

    path = Path(workbook_path).expanduser()
    sheet_name = f"{run_date.year}{MARKET_SHEET_SUFFIX}"
    row = find_date_row_in_workbook(path, run_date, sheet_name)
    workbook = workbook_for_write(path)
    sheet = require_worksheet(workbook, sheet_name)
    style_row = find_style_source_row(sheet, run_date, row)
    start_column_index = openpyxl.utils.column_index_from_string(start_column)

    written_count = 0
    skipped_count = 0
    for offset, value in enumerate(values):
        cell = sheet.cell(row=row, column=start_column_index + offset)
        if cell_holds_formula(cell) or (cell_is_non_empty(cell) and not overwrite):
            skipped_count += 1
            continue
        if style_row is not None:
            copy_numeric_cell_style(sheet.cell(row=style_row, column=start_column_index + offset), cell)
        cell.value = value
        record_written_cell(path, cell)
        written_count += 1

    save_written_workbook(path, workbook)
    end_column = start_column_index + len(values) - 1
    return {
        "workbook": str(path),
        "sheet": sheet.title,
        "row": row,
        "range": f"{start_column}{row}:{get_column_letter(end_column)}{row}",
        "count": written_count,
        "skipped": skipped_count,
    }


@_market_write
def write_unit_cost_price_values(
    workbook_path: Path | str,
    run_date: date,
    values: list[int | float],
    *,
    overwrite: bool = False,
) -> dict[str, Any]:
    if len(values) != 11:
        raise ValueError(f"需要写入 11 个单位变动成本对应电价，实际收到 {len(values)} 个")

    path = Path(workbook_path).expanduser()
    sheet_name = f"{run_date.year}{COST_SHEET_SUFFIX}"
    row = find_date_row_in_workbook(path, run_date, sheet_name)
    workbook = workbook_for_write(path)
    sheet = require_worksheet(workbook, sheet_name)
    style_row = find_style_source_row(sheet, run_date, row)
    start_column = openpyxl.utils.column_index_from_string(UNIT_COST_START_COLUMN)

    written_count = 0
    skipped_count = 0
    for offset, value in enumerate(values):
        cell = sheet.cell(row=row, column=start_column + offset)
        if cell_holds_formula(cell) or (cell_is_non_empty(cell) and not overwrite):
            skipped_count += 1
            continue
        if style_row is not None:
            copy_numeric_cell_style(sheet.cell(row=style_row, column=start_column + offset), cell)
        cell.value = value
        record_written_cell(path, cell)
        written_count += 1

    save_written_workbook(path, workbook)
    end_column = start_column + len(values) - 1
    return {
        "workbook": str(path),
        "sheet": sheet.title,
        "row": row,
        "range": f"{UNIT_COST_START_COLUMN}{row}:{get_column_letter(end_column)}{row}",
        "count": written_count,
        "skipped": skipped_count,
    }


@_market_write
def write_market_board_online_unit_values(
    workbook_path: Path | str,
    run_date: date,
    values: list[int | float],
    *,
    overwrite: bool = False,
) -> dict[str, Any]:
    if len(values) != 2:
        raise ValueError(f"需要写入 2 个在线机组数与检修容量数值，实际收到 {len(values)} 个")

    path = Path(workbook_path).expanduser()
    sheet_name = f"{run_date.year}{COST_SHEET_SUFFIX}"
    row = find_date_row_in_workbook(path, run_date, sheet_name)
    workbook = workbook_for_write(path)
    sheet = require_worksheet(workbook, sheet_name)
    style_row = find_style_source_row(sheet, run_date, row)

    written_count = 0
    skipped_count = 0
    cells = []
    capacity_column = _maintenance_capacity_column(sheet, _column_headers(sheet, 32))
    for column_name, value in zip(("AA", capacity_column), values):
        column = openpyxl.utils.column_index_from_string(column_name)
        cell = sheet.cell(row=row, column=column)
        cells.append(cell.coordinate)
        if cell_holds_formula(cell) or (cell_is_non_empty(cell) and not overwrite):
            skipped_count += 1
            continue
        if style_row is not None:
            copy_numeric_cell_style(sheet.cell(row=style_row, column=column), cell)
        cell.value = value
        record_written_cell(path, cell)
        written_count += 1

    save_written_workbook(path, workbook)
    return {
        "workbook": str(path),
        "sheet": sheet.title,
        "row": row,
        "range": ",".join(cells),
        "count": written_count,
        "skipped": skipped_count,
    }


@_market_write
def write_spot_clearing_unit_count_values(
    workbook_path: Path | str,
    run_date: date,
    values: list[int | float],
    *,
    overwrite: bool = False,
) -> dict[str, Any]:
    if len(values) != 2:
        raise ValueError(f"需要写入 2 个燃煤和燃气开机台数，实际收到 {len(values)} 个")

    path = Path(workbook_path).expanduser()
    sheet_name = f"{run_date.year}{COST_SHEET_SUFFIX}"
    row = find_date_row_in_workbook(path, run_date, sheet_name)
    workbook = workbook_for_write(path)
    sheet = require_worksheet(workbook, sheet_name)
    style_row = find_style_source_row(sheet, run_date, row)
    start_column = openpyxl.utils.column_index_from_string(
        SPOT_CLEARING_UNIT_COUNT_START_COLUMN
    )

    written_count = 0
    skipped_count = 0
    for offset, value in enumerate(values):
        cell = sheet.cell(row=row, column=start_column + offset)
        if cell_holds_formula(cell) or (cell_is_non_empty(cell) and not overwrite):
            skipped_count += 1
            continue
        if style_row is not None:
            copy_numeric_cell_style(sheet.cell(row=style_row, column=start_column + offset), cell)
        cell.value = value
        record_written_cell(path, cell)
        written_count += 1

    save_written_workbook(path, workbook)
    return {
        "workbook": str(path),
        "sheet": sheet.title,
        "row": row,
        "range": (
            f"{SPOT_CLEARING_UNIT_COUNT_START_COLUMN}{row}:"
            f"{SPOT_CLEARING_UNIT_COUNT_END_COLUMN}{row}"
        ),
        "count": written_count,
        "skipped": skipped_count,
    }


@_market_write
def copy_previous_day_unit_operation_mode(
    workbook_path: Path | str,
    run_date: date,
    *,
    overwrite: bool = False,
) -> dict[str, Any]:
    path = Path(workbook_path).expanduser()
    source_date = run_date - timedelta(days=1)
    sheet_name = f"{run_date.year}{COST_SHEET_SUFFIX}"
    target_row = find_date_row_in_workbook(path, run_date, sheet_name)
    workbook = workbook_for_write(path)
    sheet = require_worksheet(workbook, sheet_name)
    source_sheet = sheet
    if source_date.year != run_date.year:
        # Some annual templates keep a reference row for the previous Dec 31.
        date_index = active_session_for(path).date_index(sheet)
        if source_date not in date_index.date_rows:
            source_sheet = require_worksheet(workbook, f"{source_date.year}{COST_SHEET_SUFFIX}")
    source_row = find_date_row(source_sheet, source_date)
    start_column = openpyxl.utils.column_index_from_string(OPERATION_MODE_START_COLUMN)
    end_column = openpyxl.utils.column_index_from_string(OPERATION_MODE_END_COLUMN)

    written_count = 0
    skipped_count = 0
    for column in range(start_column, end_column + 1):
        source = source_sheet.cell(row=source_row, column=column)
        target = sheet.cell(row=target_row, column=column)
        if cell_holds_formula(target) or (cell_is_non_empty(target) and not overwrite):
            skipped_count += 1
            continue
        copy_cell_style(source, target)
        target.value = source.value
        record_written_cell(path, target)
        written_count += 1

    save_written_workbook(path, workbook)
    return {
        "workbook": str(path),
        "sheet": sheet.title,
        "sourceDate": source_date.isoformat(),
        "sourceRow": source_row,
        "row": target_row,
        "range": operation_mode_range(target_row),
        "count": written_count,
        "skipped": skipped_count,
    }


def fetch_values_or_skip(label: str, fetcher, *, attempts: int = 3):
    for attempt in range(1, attempts + 1):
        checkpoint()
        try:
            return fetcher()
        except PlaywrightError as exc:
            if attempt < attempts:
                log(f"{label}读取失败，正在重试 {attempt + 1}/{attempts}：{exc}")
                continue
            log(f"跳过{label}：连续 {attempts} 次读取失败：{exc}")
            record_task_output(warnings=(f"{label}未写入",))
            return None
        except (RuntimeError, ValueError) as exc:
            log(f"跳过{label}：{exc}")
            record_task_output(warnings=(f"{label}未写入",))
            return None


def run_update(
    workbook_path: Path,
    run_date: date,
    *,
    headless: bool,
    overwrite: bool = True,
    create_backup: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    return run_update_range(
        workbook_path, run_date, run_date, headless=headless,
        overwrite=overwrite, create_backup=create_backup, dry_run=dry_run,
    )[0]


def run_update_range(
    workbook_path: Path,
    start_date: date,
    end_date: date,
    *,
    headless: bool,
    overwrite: bool = True,
    create_backup: bool = True,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    if end_date < start_date:
        raise ValueError("结束日期不能早于开始日期。")
    checkpoint()
    market_start = start_date - timedelta(days=max(MARKET_DAY_AHEAD_LAG, MARKET_REALTIME_LAG, MARKET_SETTLEMENT_LAG))
    cost_start = start_date - timedelta(days=1)
    ensure_workbook_accessible(workbook_path, years=range(start_date.year, end_date.year + 1),
                               market_years=range(market_start.year, end_date.year + 1),
                               cost_reference=cost_start if cost_start.year < start_date.year else None)
    config = load_config()
    config.headless = headless
    total = (end_date - start_date).days + 1
    results = []

    with excel_session(), AuthStateLock(), sync_playwright() as playwright, workbook_write_session(
        workbook_path, create_backup=create_backup, dry_run=True
    ) as session:
        context = launch_context(playwright, headless=config.headless)
        try:
            ensure_login(context, config)
            checkpoint()
            for offset in range(total):
                checkpoint()
                run_date = start_date + timedelta(days=offset)
                action = "预览市场表（不写入）" if dry_run else "更新市场表"
                log(f"[{offset + 1}/{total}] {action}，基准日期 {run_date}。")
                try:
                    result = _update_for_date(workbook_path, run_date, context,
                                              overwrite=overwrite, dry_run=dry_run)
                    if not dry_run:
                        session.commit()
                except TaskCancelled:
                    raise
                except Exception:
                    log(f"基准日期 {run_date} 更新失败，已停止后续日期。")
                    raise
                results.append(result)
                if dry_run:
                    cells = sum(item.get("count", 0) for item in result.values() if item)
                    skipped = sum(item.get("skipped", 0) for item in result.values() if item)
                    log(f"基准日期 {run_date} 预览完成，预计写入 {cells} 格，跳过 {skipped} 格。")
                else:
                    if session.backup:
                        log(f"备份：{session.backup}")
                        session.backup = None
                        create_backup = False
                    log(f"基准日期 {run_date} 更新完成。")
        finally:
            context.close()
    return results


def _update_for_date(
    workbook_path: Path,
    run_date: date,
    context,
    *,
    overwrite: bool,
    dry_run: bool = False,
) -> dict[str, Any]:
    write_status = "预计写入" if dry_run else "已写入"
    log(
        "正在读取现货运行日报市场负荷信息-日前："
        f"{run_date.isoformat()}（基准日期 D）"
    )
    day_ahead_values = fetch_values_or_skip(
        "现货运行日报市场负荷信息-日前",
        lambda: fetch_day_ahead_load_values(
            context,
            run_date,
        ),
    )
    day_ahead_summary = None
    if day_ahead_values is not None:
        log("已读取 20 个日前市场负荷数值。")
        day_ahead_summary = write_day_ahead_load_values(
            workbook_path,
            run_date,
            day_ahead_values,
            overwrite=overwrite,
        )
        log(
            f"{write_status}：{day_ahead_summary['sheet']}!{day_ahead_summary['range']} "
            f"（{write_count_text(day_ahead_summary)}）"
        )
    market_date = day_ahead_market_source_date(run_date)
    log(
        "正在读取现货运行日报日前市场："
        f"{market_date.isoformat()}（基准日期 {run_date.isoformat()} 的 D-1）"
    )
    day_ahead_market_values = fetch_values_or_skip(
        "现货运行日报日前市场",
        lambda: fetch_day_ahead_market_values(
            context,
            market_date,
        ),
    )
    day_ahead_market_summary = None
    if day_ahead_market_values is not None:
        log("已读取发电侧申报均价起 12 个日前市场数值。")
        day_ahead_market_summary = write_day_ahead_market_values(
            workbook_path,
            market_date,
            day_ahead_market_values,
            overwrite=overwrite,
        )
        log(
            f"{write_status}：{day_ahead_market_summary['sheet']}!{day_ahead_market_summary['range']} "
            f"（{write_count_text(day_ahead_market_summary)}）"
        )
    realtime_market_date = realtime_market_source_date(run_date)
    log(
        "正在读取现货运行日报实时市场："
        f"{realtime_market_date.isoformat()}（基准日期 {run_date.isoformat()} 的 D-2）"
    )
    realtime_market_values = fetch_values_or_skip(
        "现货运行日报实时市场",
        lambda: fetch_realtime_market_values(
            context,
            realtime_market_date,
        ),
    )
    realtime_market_summary = None
    if realtime_market_values is not None:
        log("已读取发电侧成交电量等 4 个实时市场数值。")
        realtime_market_summary = write_realtime_market_values(
            workbook_path,
            realtime_market_date,
            realtime_market_values,
            overwrite=overwrite,
        )
        log(
            f"{write_status}：{realtime_market_summary['sheet']}!{realtime_market_summary['range']} "
            f"（{write_count_text(realtime_market_summary)}）"
        )
    generation_settlement_date = generation_settlement_source_date(run_date)
    log(
        "正在读取现货运行日报发电侧结算："
        f"{generation_settlement_date.isoformat()}（基准日期 {run_date.isoformat()} 的 D-6）"
    )
    generation_settlement_values = fetch_values_or_skip(
        "现货运行日报发电侧结算",
        lambda: fetch_generation_settlement_values(
            context,
            generation_settlement_date,
        ),
    )
    generation_settlement_summary = None
    if generation_settlement_values is not None:
        log("已读取 12 个发电侧结算数值。")
        generation_settlement_summary = write_generation_settlement_values(
            workbook_path,
            generation_settlement_date,
            generation_settlement_values,
            overwrite=overwrite,
        )
        log(
            f"{write_status}：{generation_settlement_summary['sheet']}!{generation_settlement_summary['range']} "
            f"（{write_count_text(generation_settlement_summary)}）"
        )
    user_settlement_date = user_settlement_source_date(run_date)
    log(
        "正在读取现货运行日报用电侧结算："
        f"{user_settlement_date.isoformat()}（基准日期 {run_date.isoformat()} 的 D-6）"
    )
    user_settlement_values = fetch_values_or_skip(
        "现货运行日报用电侧结算",
        lambda: fetch_user_settlement_values(
            context,
            user_settlement_date,
        ),
    )
    user_settlement_summary = None
    if user_settlement_values is not None:
        log("已读取 7 个用电侧结算数值。")
        user_settlement_summary = write_user_settlement_values(
            workbook_path,
            user_settlement_date,
            user_settlement_values,
            overwrite=overwrite,
        )
        log(
            f"{write_status}：{user_settlement_summary['sheet']}!{user_settlement_summary['range']} "
            f"（{write_count_text(user_settlement_summary)}）"
        )
    load_date = actual_load_source_date(run_date)
    log(
        "正在读取现货运行日报市场负荷信息："
        f"{load_date.isoformat()}（基准日期 {run_date.isoformat()} 的 D-2）"
    )
    values = fetch_values_or_skip(
        "现货运行日报市场负荷信息-实际",
        lambda: fetch_actual_load_values(
            context,
            load_date,
        ),
    )
    summary = None
    if values is not None:
        log("已读取 20 个市场负荷数值。")
        summary = write_actual_load_values(workbook_path, load_date, values, overwrite=overwrite)
        log(
            f"{write_status}：{summary['sheet']}!{summary['range']} "
            f"（{write_count_text(summary)}）"
        )
    log(f"正在读取现货基础信息报送机组成本信息：{run_date.isoformat()}")
    cost_values = fetch_values_or_skip(
        "现货基础信息报送机组成本信息",
        lambda: fetch_unit_cost_price_values(
            context,
            run_date,
        ),
    )
    cost_summary = None
    if cost_values is not None:
        log("已读取 11 个单位变动成本对应电价。")
        cost_summary = write_unit_cost_price_values(
            workbook_path,
            run_date,
            cost_values,
            overwrite=overwrite,
        )
        log(
            f"{write_status}：{cost_summary['sheet']}!{cost_summary['range']} "
            f"（{write_count_text(cost_summary)}）"
        )
    log(
        "正在读取省内现货交易市场行情看板在线机组数与检修容量："
        f"{run_date.isoformat()}（基准日期 D）"
    )
    market_board_values = fetch_values_or_skip(
        "省内现货交易市场行情看板在线机组数与检修容量",
        lambda: fetch_market_board_online_unit_values(context, run_date),
    )
    market_board_summary = None
    if market_board_values is not None:
        log("已读取在线机组数与省内机组预测检修容量 2 个数值。")
        market_board_summary = write_market_board_online_unit_values(
            workbook_path,
            run_date,
            market_board_values,
            overwrite=overwrite,
        )
        log(
            f"{write_status}：{market_board_summary['sheet']}!{market_board_summary['range']} "
            f"（{write_count_text(market_board_summary)}）"
        )
    log(
        "正在读取公有数据管理现货分时分类型出清电量日前燃煤和燃气："
        f"{run_date.isoformat()}（基准日期 D）"
    )
    spot_clearing_values = fetch_values_or_skip(
        "公有数据管理现货分时分类型出清电量日前燃煤和燃气",
        lambda: fetch_spot_clearing_unit_count_values(context, run_date),
    )
    spot_clearing_summary = None
    if spot_clearing_values is not None:
        log("已读取日前燃煤 23:00 和燃气全天最大开机台数 2 个数值。")
        spot_clearing_summary = write_spot_clearing_unit_count_values(
            workbook_path,
            run_date,
            spot_clearing_values,
            overwrite=overwrite,
        )
        log(
            f"{write_status}：{spot_clearing_summary['sheet']}!{spot_clearing_summary['range']} "
            f"（{write_count_text(spot_clearing_summary)}）"
        )
    log(
        "正在复制机组运行方式："
        f"{(run_date - timedelta(days=1)).isoformat()} -> {run_date.isoformat()}"
    )
    operation_summary = copy_previous_day_unit_operation_mode(
        workbook_path,
        run_date,
        overwrite=overwrite,
    )
    log(
        f"{write_status}：{operation_summary['sheet']}!{operation_summary['range']} "
        f"（{write_count_text(operation_summary)}，来自第 {operation_summary['sourceRow']} 行）"
    )
    return {
        "dayAheadLoad": day_ahead_summary,
        "dayAheadMarket": day_ahead_market_summary,
        "realtimeMarket": realtime_market_summary,
        "generationSettlement": generation_settlement_summary,
        "userSettlement": user_settlement_summary,
        "actualLoad": summary,
        "unitCostPrices": cost_summary,
        "marketBoardOnlineUnit": market_board_summary,
        "spotClearingUnitCounts": spot_clearing_summary,
        "unitOperationMode": operation_summary,
    }


def login_only(*, headless: bool) -> None:
    config = load_config()
    config.headless = headless
    with AuthStateLock():
        with sync_playwright() as playwright:
            context = launch_context(playwright, headless=config.headless)
            try:
                interactive_login(context, config)
            finally:
                context.close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="抓取网页市场数据并更新市场 Excel。")
    parser.add_argument("--date", help="单个基准运行日期，格式 YYYY-MM-DD")
    parser.add_argument("--start-date", help="首个基准运行日期，格式 YYYY-MM-DD")
    parser.add_argument("--end-date", help="最后一个基准运行日期，格式 YYYY-MM-DD")
    parser.add_argument("--workbook", type=Path, help="要写入的 Excel 文件")
    parser.add_argument("--login", action="store_true", help="打开登录窗口并保存登录态")
    parser.add_argument("--headed", action="store_true", help="使用可见浏览器窗口")
    parser.add_argument("--skip-existing", action="store_true", help="已有非空单元格时跳过，不覆盖")
    parser.add_argument("--no-backup", action="store_true", help="写入前不生成时间戳备份")
    parser.add_argument("--dry-run", action="store_true", help="抓取并预览变更，不写入工作簿或创建备份")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    headless = not args.headed
    if args.login:
        login_only(headless=headless)
        return 0

    if args.date and (args.start_date is not None or args.end_date is not None):
        raise SystemExit("--date 不能与 --start-date 或 --end-date 同时使用。")
    if not args.workbook or not (args.date or (args.start_date and args.end_date)):
        raise SystemExit("请提供 --workbook，以及 --date 或完整的 --start-date 和 --end-date。")

    try:
        results = run_update_range(
            args.workbook,
            parse_date(args.date or args.start_date),
            parse_date(args.date or args.end_date),
            headless=headless,
            overwrite=not args.skip_existing,
            create_backup=not args.no_backup,
            dry_run=args.dry_run,
        )
        skipped = sum(item.get("skipped", 0) for result in results for item in result.values() if item)
        warnings = (f"跳过 {skipped} 个非空单元格",) if skipped else ()
        record_task_output(outputs=() if args.dry_run else (args.workbook,), warnings=warnings)
        return 0
    except TaskCancelled:
        raise
    except KeyboardInterrupt:
        print("已取消。", file=sys.stderr)
        return 130
    except Exception as exc:
        from toolbox_cli_login import emit_login_error
        emit_login_error(exc)
        print(f"失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
