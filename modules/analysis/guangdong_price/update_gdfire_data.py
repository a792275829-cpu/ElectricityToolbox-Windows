from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from copy import copy
from datetime import date, datetime, time as datetime_time, timedelta
import hashlib
import http.cookiejar
import json
import math
import os
from pathlib import Path
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from uuid import uuid4

import numpy as np
import pandas as pd
from openpyxl import Workbook, load_workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles.numbers import BUILTIN_FORMATS, BUILTIN_FORMATS_MAX_SIZE
from openpyxl.utils import get_column_letter
from openpyxl.utils.datetime import (
    CALENDAR_MAC_1904, CALENDAR_WINDOWS_1900, from_ISO8601, to_excel, time_to_days, timedelta_to_days,
)


BASE_URL = "https://xhxt.chng.com.cn"
PROVINCE_AREA_ID = "044"
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR.parents[2]) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR.parents[2]))
from shared.common.cancellation import checkpoint
from shared.auth.credentials import read_login_config
from shared.common.dates import normalize_date_input
from shared.excel.read import read_cell_snapshots
from shared.native.excel import excel_session, read_model_frame
from shared.native.workbook import read_snapshots as native_read_snapshots
from shared.native.write import apply_table_style, read_table_layout, save_frame
from shared.excel.workbook_commit import (
    assert_workbook_unchanged, backup_workbook, workbook_commit_lock, workbook_fingerprint,
)

if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
from gd_price_forecast.paths import DEFAULT_BASE_WORKBOOK, DEFAULT_MASTER_WORKBOOK, resolve_module_path, resolve_paths

from shared.common.storage import data_path, sync_file

CONFIG_PATH = data_path(SCRIPT_DIR / "config.json")
SHARED_CONFIG_PATH = data_path(SCRIPT_DIR.parents[2] / "modules" / "collectors" / "online_energy" / "config.json")


def load_config(path: Path = CONFIG_PATH) -> dict[str, object]:
    selected = path if path.is_file() else SHARED_CONFIG_PATH
    config = read_login_config(path, SHARED_CONFIG_PATH, workspace=SHARED_CONFIG_PATH.parent.parent)
    if not str(config.get("username") or "").strip() or not str(
        config.get("password") or ""
    ):
        raise ValueError(f"配置文件缺少 username 或 password：{selected}")
    return config

FORECAST_LOAD_COLUMNS = {
    "1": "日前统调负荷(MW)",
    "2": "日前A类电源出力(MW)",
    "3": "日前地方电源出力(MW)",
    "4": "日前西电东送电力(MW)",
    "5": "日前粤港联络线(MW)",
    "6": "日前B类竞价空间(MW)",
    "18": "日前发电总出力(MW)",
    "19": "日前光伏出力(MW)",
    "20": "日前风电出力(MW)",
    "22": "日前水电(含抽)蓄总出力(MW)",
}

ACTUAL_LOAD_COLUMNS = {
    "1": "实际统调负荷(MW)",
    "2": "实际A类电源出力(MW)",
    "3": "实际地方电源出力(MW)",
    "4": "实际西电东送电力(MW)",
    "5": "实际粤港联络线(MW)",
    "6": "实际B类竞价空间(MW)",
    "12": "实际风电(MW)",
    "13": "实际光伏(MW)",
    "14": "实际水电(MW)",
    "15": "实际火电(MW)",
    "16": "实际生物质(MW)",
    "17": "实际其他(MW)",
    "18": "实际发电总出力(MW)",
    "21": "实际新能源总出力(MW)",
    "22": "实际水电(含抽)蓄总出力(MW)",
}


class GDFireClient:
    def __init__(self) -> None:
        context = ssl.create_default_context()
        self.cookies = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookies),
            urllib.request.HTTPSHandler(context=context),
        )

    # Windows 客户端只有 urllib 的 cookiejar，没有浏览器进程需要释放；
    # 保留上下管理器接口，让更新流程与 mac 版共用同一个调用形状。
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def _json_request(
        self,
        path: str,
        *,
        params: dict[str, object] | None = None,
        method: str = "GET",
        data: dict[str, object] | None = None,
    ) -> dict[str, object]:
        url = BASE_URL + path
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        body = None if data is None else json.dumps(data).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=body,
            method=method,
            headers={
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json;charset=UTF-8",
                "Origin": BASE_URL,
                "Referer": BASE_URL + "/gdfire/SpotDecisionSupport/InfoCompare",
            },
        )
        for attempt in range(4):
            checkpoint()
            try:
                with self.opener.open(request, timeout=120) as response:
                    payload = json.load(response)
                break
            except (urllib.error.URLError, OSError) as error:
                if isinstance(error, urllib.error.HTTPError):
                    transient = 500 <= error.code <= 599
                else:
                    reason = error.reason if isinstance(error, urllib.error.URLError) else error
                    transient = isinstance(reason, (TimeoutError, ConnectionError)) or (
                        isinstance(reason, socket.gaierror) and reason.errno == socket.EAI_AGAIN
                    )
                if attempt == 3 or not transient:
                    raise
                if isinstance(error, urllib.error.HTTPError):
                    error.close()
                deadline = time.monotonic() + 0.5 * 2**attempt
                while (remaining := deadline - time.monotonic()) > 0:
                    checkpoint()
                    time.sleep(min(remaining, 0.1))
        if payload.get("retCode") != "T200":
            raise RuntimeError(
                f"{path}: {payload.get('retCode')} {payload.get('retMsg')} "
                f"{payload.get('data')}"
            )
        return payload

    def login(self, username: str, password: str) -> None:
        public_key = self._json_request(
            "/usercenter/web/pf/login/info/publicKey"
        )["data"]
        from shared.auth.qingneng_login import rsa_encrypt_password
        encrypted = rsa_encrypt_password(public_key, password)
        self._json_request(
            "/usercenter/web/login",
            method="POST",
            params={
                "loginMode": 2,
                "username": username,
                "password": encrypted,
            },
        )

    def get(self, path: str, params: dict[str, object]) -> dict[str, object]:
        return self._json_request(path, params=params)


def save_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def empty_time_frame(start_date: str, end_date: str) -> pd.DataFrame:
    dates = pd.date_range(start_date, end_date, freq="D")
    times = pd.timedelta_range("00:00:00", "23:45:00", freq="15min")
    index = pd.MultiIndex.from_product([dates, range(96)], names=["日期", "时点序号"])
    frame = index.to_frame(index=False)
    frame["时刻"] = frame["时点序号"].map(
        lambda value: str(times[value]).split()[-1][:5]
    )
    return frame


def latest_period_records(records: list[dict[str, object]]) -> list[dict[str, object]]:
    valid = [
        record
        for record in records
        if record.get("date") and len(record.get("loadVal") or []) == 96
    ]
    valid.sort(
        key=lambda record: (
            str(record.get("date")),
            str(record.get("versionDate") or ""),
            int(record.get("versionNo") or -1),
        )
    )
    latest: dict[str, dict[str, object]] = {}
    for record in valid:
        latest[str(record["date"])[:10]] = record
    return list(latest.values())


def apply_period_list(
    frame: pd.DataFrame,
    records: list[dict[str, object]],
    column: str,
) -> None:
    positions = None
    for record in latest_period_records(records):
        date = pd.Timestamp(str(record["date"])[:10])
        values = [float("nan") if value is None else value for value in record["loadVal"]]
        if positions is None:
            positions = frame.groupby("日期", sort=False).indices
        rows = positions.get(date)
        selector = frame.index[rows] if rows is not None else frame["日期"].eq(date)
        frame.loc[selector, column] = values


def apply_price_list(
    frame: pd.DataFrame,
    records: list[dict[str, object]],
    value_key: str,
    column: str,
) -> None:
    positions = None
    for record in records or []:
        values = record.get(value_key) or []
        if not record.get("date") or len(values) != 96:
            continue
        date = pd.Timestamp(str(record["date"])[:10])
        numeric_values = [float("nan") if value is None else value for value in values]
        if positions is None:
            positions = frame.groupby("日期", sort=False).indices
        rows = positions.get(date)
        selector = frame.index[rows] if rows is not None else frame["日期"].eq(date)
        frame.loc[selector, column] = numeric_values


def build_increment(
    start_date: str,
    end_date: str,
    load_payload: dict[str, object],
    price_payload: dict[str, object],
) -> pd.DataFrame:
    frame = empty_time_frame(start_date, end_date)
    load_data = load_payload["data"]
    for item in load_data.get("dataNetLoadDTOList", []):
        load_type = str(item.get("loadType"))
        if load_type in FORECAST_LOAD_COLUMNS:
            apply_period_list(
                frame,
                item.get("forecastPeriodList") or [],
                FORECAST_LOAD_COLUMNS[load_type],
            )
        if load_type in ACTUAL_LOAD_COLUMNS:
            apply_period_list(
                frame,
                item.get("actualPeriodList") or [],
                ACTUAL_LOAD_COLUMNS[load_type],
            )

    frame["日前西电东送电力与B类竞价空间总加(MW)"] = (
        frame.get("日前西电东送电力(MW)", np.nan) + frame.get("日前B类竞价空间(MW)", np.nan)
    )

    price_data = price_payload["data"]
    apply_price_list(
        frame,
        price_data.get("preAvgNodePriceDTOList") or [],
        "avgNodePrice",
        "全省日前平均电价",
    )
    apply_price_list(
        frame,
        price_data.get("rtAvgNodePriceDTOList") or [],
        "avgNodePrice",
        "全省实时平均电价",
    )
    return frame.drop(columns=["时点序号"])


def read_data_workbook(path: Path) -> pd.DataFrame:
    return read_model_frame(path)


def duplicate_data_columns(frame: pd.DataFrame) -> list[tuple[str, str]]:
    """Find fully identical, non-empty data columns while preserving semantics."""
    candidates = [column for column in frame.columns if column not in {"日期", "时刻"}]
    buckets: dict[str, list[str]] = {}
    duplicates: list[tuple[str, str]] = []
    for column in candidates:
        series = frame[column]
        if not series.notna().any():
            continue
        digest = hashlib.sha256(
            pd.util.hash_pandas_object(series, index=False).values.tobytes()
        ).hexdigest()
        for original in buckets.get(digest, []):
            if frame[original].equals(series):
                duplicates.append((original, column))
                break
        else:
            buckets.setdefault(digest, []).append(column)
    return duplicates


def deduplicate_columns(frame: pd.DataFrame) -> tuple[pd.DataFrame, list[tuple[str, str]]]:
    """Keep the first repeated header/value column and report what was removed."""
    cleaned = frame.loc[:, ~frame.columns.duplicated(keep="first")].copy()
    duplicates = duplicate_data_columns(cleaned)
    protected = {*FORECAST_LOAD_COLUMNS.values(), *ACTUAL_LOAD_COLUMNS.values(),
                 "全省日前平均电价", "全省实时平均电价", "日前西电东送电力与B类竞价空间总加(MW)"}
    duplicates = [(first, duplicate) for first, duplicate in duplicates if duplicate not in protected]
    if duplicates:
        cleaned = cleaned.drop(columns=[duplicate for _, duplicate in duplicates])
    return cleaned, duplicates


def merge_with_base(base_path: Path, increment: pd.DataFrame) -> pd.DataFrame:
    return merge_data_frames(read_data_workbook(base_path), increment)


def _merge_changed_rows(base, increment, value_columns):
    """Group only keys touched by an increment when historical keys are unique."""
    from pandas.api.types import is_numeric_dtype, is_datetime64_any_dtype
    keys = ["日期", "时刻"]
    if base[keys].isna().any().any() or increment[keys].isna().any().any():
        return None
    if base.duplicated(keys).any():
        return None
    if any(not (is_numeric_dtype(dtype) or is_datetime64_any_dtype(dtype) or isinstance(dtype, pd.StringDtype))
           for dtype in base.dtypes):
        return None
    existing_keys = pd.MultiIndex.from_frame(base[keys])
    changed_keys = pd.MultiIndex.from_frame(increment[keys])
    touched = existing_keys.isin(changed_keys)
    changed = pd.concat([base.loc[touched], increment], ignore_index=True)
    changed = changed.sort_values(keys)
    grouped = changed.groupby(keys, as_index=False, sort=True)[value_columns].last()
    if not grouped.dtypes.reindex(base.columns).equals(base.dtypes):
        return None
    result = pd.concat([base.loc[~touched], grouped], ignore_index=True)
    return result.reindex(columns=keys + value_columns).sort_values(keys).reset_index(drop=True)


def merge_data_frames(base: pd.DataFrame, increment: pd.DataFrame) -> pd.DataFrame:
    """Merge existing data without serializing it through a temporary workbook."""
    base = base.copy()
    increment = increment.copy()
    removed_columns = ["日前风电(MW)", "日前光伏(MW)", "日前火电(MW)", "日前水电(MW)"]
    base = base.drop(columns=removed_columns, errors="ignore")
    increment = increment.drop(columns=removed_columns, errors="ignore")
    base, _ = deduplicate_columns(base)
    base["日期"] = pd.to_datetime(base["日期"]).dt.normalize()
    increment["日期"] = pd.to_datetime(increment["日期"]).dt.normalize()
    all_columns = list(base.columns) + [column for column in increment.columns if column not in base.columns]
    base = base.reindex(columns=all_columns)
    increment = increment.reindex(columns=all_columns)
    value_columns = [column for column in all_columns if column not in ["日期", "时刻"]]
    mode = os.environ.get("TOOLBOX_FORECAST_MERGE", "incremental")
    if mode not in {"full", "incremental"}:
        raise ValueError(f"未知总表合并方式：{mode}")
    merged = _merge_changed_rows(base, increment, value_columns) if mode == "incremental" else None
    if merged is None:
        combined = pd.concat([base, increment], ignore_index=True)
        combined = combined.sort_values(["日期", "时刻"])
        merged = (
            combined.groupby(["日期", "时刻"], as_index=False, sort=True)[value_columns]
            .last()
            .sort_values(["日期", "时刻"])
        )
    merged, _ = deduplicate_columns(merged)
    if merged.duplicated(["日期", "时刻"]).any():
        raise RuntimeError("合并后仍存在重复的日期+时刻记录")
    return merged


def missing_dates(frame: pd.DataFrame, end_date: str) -> list[date]:
    """Retry missing canonical slots, price labels and partially published curves."""
    if frame.empty:
        return []
    normalized = frame.copy()
    normalized["日期"] = pd.to_datetime(normalized["日期"], errors="raise").dt.normalize()
    end = pd.Timestamp(end_date).normalize()
    start = normalized["日期"].min()
    slots = {f"{hour:02d}:{minute:02d}" for hour in range(24) for minute in (0, 15, 30, 45)}
    # Optional curves may have no publication at all. Once a field has appeared,
    # retry holes in it as well as the mandatory DA price label. Recent dates are
    # refreshed separately so newly published optional fields can be discovered.
    known = {*FORECAST_LOAD_COLUMNS.values(), *ACTUAL_LOAD_COLUMNS.values(), "全省实时平均电价"}
    required = ["全省日前平均电价"] + [column for column in normalized.columns
        if column in known and normalized[column].notna().any()]
    groups = dict(tuple(normalized.groupby("日期", sort=False)))
    # 全表一次数值化与有限性判定，再按日期聚合，避免逐日 reindex+apply+isfinite。
    numeric = normalized.reindex(columns=required).apply(pd.to_numeric, errors="coerce")
    finite = np.isfinite(numeric.to_numpy(dtype=float)).all(axis=1)
    finite_by_date = pd.Series(finite, index=normalized.index).groupby(normalized["日期"], sort=False).all()
    missing = []
    for day in pd.date_range(start, end, freq="D"):
        rows = groups.get(day)
        if rows is None or len(rows) != 96 or set(rows["时刻"]) != slots:
            missing.append(day.date())
            continue
        if not finite_by_date.get(day, False):
            missing.append(day.date())
    return missing


def workbook_layout(path: Path, sheet_name: str = "整合数据") -> dict[str, dict[str, object]]:
    """Read widths and representative styles keyed by header name."""
    return read_table_layout(path, sheet_name)


_CURRENT_SOURCE = object()


def _verify_large_xlsx_native(temporary, frame, sheet_name, layout):
    indexes = {0, len(frame) - 1} if len(frame) else set()
    target_rows = sorted({1, *(index + 2 for index in indexes)})
    native = native_read_snapshots(temporary, {sheet_name: target_rows})
    if native is None:
        return False
    epoch = CALENDAR_MAC_1904 if native.get("epoch1904") else CALENDAR_WINDOWS_1900
    format_ids = native.get("format_ids") or [0]
    custom_formats = native.get("custom_formats") or {}

    def fmt_for(style_idx):
        fid = format_ids[style_idx] if 0 <= style_idx < len(format_ids) else 0
        if fid < BUILTIN_FORMATS_MAX_SIZE:
            return BUILTIN_FORMATS.get(fid, "General")
        return custom_formats.get(str(fid), "General")

    def decode_cell(raw, kind):
        if isinstance(raw, dict) and "number_text" in raw:
            return int(raw["number_text"]) if raw.get("integer") else float(raw["number_text"])
        if raw is not None and kind == "d":
            return from_ISO8601(raw)
        return raw

    sheet_rows = native["sheets"].get(sheet_name, {})
    header_map = {
        int(col): decode_cell(val, kind)
        for col, val, kind, _ in sheet_rows.get("1", [])
    }
    max_header_col = max(header_map, default=0)
    actual_headers = [header_map.get(col) for col in range(1, max_header_col + 1)]
    if actual_headers != list(frame.columns):
        raise RuntimeError("总表保存后表头回读不一致")

    def excel_value(value):
        if isinstance(value, datetime_time):
            return time_to_days(value)
        if isinstance(value, timedelta):
            return timedelta_to_days(value)
        if isinstance(value, (date, datetime)) and not pd.isna(value):
            return to_excel(value, epoch)
        if isinstance(value, str):
            return ILLEGAL_CHARACTERS_RE.sub("", value)[:32767] or None
        return value

    for index in indexes:
        row_cells = {
            int(col): (decode_cell(val, kind), fmt_for(int(style_idx)))
            for col, val, kind, style_idx in sheet_rows.get(str(index + 2), [])
        }
        for column, name in enumerate(frame.columns):
            expected = frame.iloc[index, column]
            actual, number_format = row_cells.get(column + 1, (None, None))
            if actual is None and number_format is None:
                number_format = "General"
            expected, actual = excel_value(expected), excel_value(actual)
            if pd.isna(expected):
                matches = actual is None
            elif isinstance(expected, (int, float, np.number)) and not isinstance(expected, (bool, np.bool_)):
                matches = isinstance(actual, (int, float)) and math.isclose(float(expected), float(actual), rel_tol=1e-12, abs_tol=1e-12)
            else:
                matches = actual == expected
            if not matches or (str(name) in layout and number_format != layout[str(name)]["data_style"]["number_format"]):
                raise RuntimeError(f"总表保存后数值或格式回读不一致：{name}，第{index + 2}行")
    return True


def write_large_xlsx(frame, path, sheet_name, *, format_source=None, expected_source=_CURRENT_SOURCE):
    """Verify representative values/formats before atomically publishing the table."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if expected_source is _CURRENT_SOURCE:
        expected_source = workbook_fingerprint(path) if path.is_file() else None
    temporary = path.with_name(f".{path.stem}.{uuid4().hex}.tmp.xlsx")
    layout = workbook_layout(format_source) if format_source and Path(format_source).is_file() else {}
    try:
        checkpoint()
        with excel_session():
            _write_large_xlsx(frame, temporary, sheet_name, format_source=format_source, layout=layout)
            sync_file(temporary)
            if not _verify_large_xlsx_native(temporary, frame, sheet_name, layout):
                book = load_workbook(temporary, read_only=True, data_only=False)
                try:
                    sheet = book[sheet_name]
                    if [cell.value for cell in next(sheet.iter_rows(max_row=1))] != list(frame.columns):
                        raise RuntimeError("总表保存后表头回读不一致")
                    indexes = {0, len(frame) - 1} if len(frame) else set()
                    references = [(sheet_name, f"{get_column_letter(column + 1)}{index + 2}")
                                  for index in indexes for column in range(len(frame.columns))]
                    snapshots = read_cell_snapshots(book, references)
                    def excel_value(value):
                        if isinstance(value, datetime_time):
                            return time_to_days(value)
                        if isinstance(value, timedelta):
                            return timedelta_to_days(value)
                        if isinstance(value, (date, datetime)) and not pd.isna(value):
                            return to_excel(value, book.epoch)
                        if isinstance(value, str):
                            return ILLEGAL_CHARACTERS_RE.sub("", value)[:32767] or None
                        return value

                    for index in indexes:
                        for column, name in enumerate(frame.columns):
                            expected = frame.iloc[index, column]
                            actual, number_format = snapshots[(sheet_name, f"{get_column_letter(column + 1)}{index + 2}")]
                            # Streaming writers omit unstyled blank cells. openpyxl
                            # returns EmptyCell.number_format=None for these; Excel's
                            # effective format is still General, not a lost custom style.
                            if actual is None and number_format is None:
                                number_format = "General"
                            expected, actual = excel_value(expected), excel_value(actual)
                            if pd.isna(expected):
                                matches = actual is None
                            elif isinstance(expected, (int, float, np.number)) and not isinstance(expected, (bool, np.bool_)):
                                matches = isinstance(actual, (int, float)) and math.isclose(float(expected), float(actual), rel_tol=1e-12, abs_tol=1e-12)
                            else:
                                matches = actual == expected
                            if not matches or (str(name) in layout and number_format != layout[str(name)]["data_style"]["number_format"]):
                                raise RuntimeError(f"总表保存后数值或格式回读不一致：{name}，第{index + 2}行")
                finally:
                    book.close()
        checkpoint()
        with workbook_commit_lock((path,)):
            if expected_source is not None:
                assert_workbook_unchanged(path, expected_source)
                backup_workbook(path)
                assert_workbook_unchanged(path, expected_source)
            elif path.exists():
                raise RuntimeError(f"准备期间总表输出位置出现其他文件，停止覆盖：{path}")
            temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _write_large_xlsx(
    frame: pd.DataFrame,
    path: Path,
    sheet_name: str,
    *,
    format_source: Path | None = None,
    layout: dict[str, dict[str, object]] | None = None,
) -> None:
    """Serialize to the caller-owned temporary path through the selected backend."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path
    if layout is None:
        layout = workbook_layout(format_source) if format_source and format_source.is_file() else {}
    if save_frame(frame, temporary_path, sheet_name, layout):
        return
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet(title=sheet_name)
    sheet.freeze_panes = "A2"
    style_arrays = {}
    for column, column_layout in layout.items():
        arrays = []
        for key in ("header_style", "data_style"):
            sample = WriteOnlyCell(sheet)
            apply_table_style(sample, column_layout[key])
            arrays.append(copy(sample._style))
        style_arrays[column] = arrays
    header_cells = []
    for index, column in enumerate(frame.columns, start=1):
        cell = WriteOnlyCell(sheet, value=column)
        column_layout = layout.get(str(column))
        if column_layout:
            cell._style = copy(style_arrays[str(column)][0])
            sheet.column_dimensions[get_column_letter(index)].width = column_layout["width"]
        header_cells.append(cell)
    sheet.append(header_cells)
    for row in frame.itertuples(index=False, name=None):
        cleaned = []
        for column, value in zip(frame.columns, row):
            if pd.isna(value):
                output = None
            elif isinstance(value, pd.Timestamp):
                output = value.to_pydatetime()
            elif isinstance(value, str):
                output = ILLEGAL_CHARACTERS_RE.sub("", value)
            else:
                output = value
            cell = WriteOnlyCell(sheet, value=output)
            column_layout = layout.get(str(column))
            if column_layout:
                cell._style = copy(style_arrays[str(column)][1])
            cleaned.append(cell)
        sheet.append(cleaned)
    workbook.save(temporary_path)


def build_modeling_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Keep only columns that are safe or potentially available before D+1 clears."""
    drop_columns = [
        column
        for column in frame.columns
        if column.startswith("实际")
        or "实时" in column
        or column in {"来源文件", "来源记录数"}
    ]
    result = frame.drop(columns=drop_columns, errors="ignore").copy()
    keep = ["日期", "时刻", "全省日前平均电价"]
    empty = [
        column
        for column in result.columns
        if column not in keep and result[column].isna().all()
    ]
    return result.drop(columns=empty)


def fetch_increment(client: GDFireClient, start: str, end: str) -> pd.DataFrame:
    """Bound API response size while sharing one tool-local authenticated session."""
    frames = []
    with ThreadPoolExecutor(max_workers=1) as worker:
        for batch_start in pd.date_range(start, end, freq="31D"):
            checkpoint()
            batch_end = min(batch_start + pd.Timedelta(days=30), pd.Timestamp(end))
            first, last = str(batch_start.date()), str(batch_end.date())
            print(f"补抓总表数据：{first} 至 {last}", flush=True)
            dates = {"startDate": first, "endDate": last}
            prices = worker.submit(
                copy_context().run, client.get, "/gdfire/api/data/price/avg/node/price", dates,
            )
            load_payload = client.get("/gdfire/api/data/net/load", {**dates, "provinceAreaId": PROVINCE_AREA_ID})
            frames.append(build_increment(first, last, load_payload, prices.result()))
    return pd.concat(frames, ignore_index=True, sort=False)


def master_date_window(run_date: str) -> tuple[pd.Timestamp, pd.Timestamp]:
    """Keep the last calendar year, with D included and its anniversary excluded."""
    end = pd.Timestamp(normalize_date_input(run_date))
    return end - pd.DateOffset(years=1) + pd.Timedelta(days=1), end


def trim_master_frame(frame: pd.DataFrame, start, end) -> pd.DataFrame:
    dates = pd.to_datetime(frame["日期"], errors="raise").dt.normalize()
    return frame.loc[dates.between(start, end)].copy()


def update_master_workbook(
    *,
    run_date: str | None = None,
    config_path: Path = CONFIG_PATH,
    master_workbook: Path | None = None,
) -> dict[str, object]:
    """Fill gaps within the last calendar year and atomically discard other dates."""
    config = load_config(config_path)
    paths = resolve_paths(SCRIPT_DIR, config_path)
    master_path = (
        resolve_module_path(master_workbook, SCRIPT_DIR)
        if master_workbook is not None else paths["masterWorkbook"]
    )
    base_path = paths["initialWorkbook"]
    end_date = normalize_date_input(run_date) if run_date is not None else date.today().isoformat()
    window_start, window_end = master_date_window(end_date)

    master_fingerprint = workbook_fingerprint(master_path) if master_path.is_file() else None
    if master_fingerprint is not None:
        current = read_data_workbook(master_path)
        assert_workbook_unchanged(master_path, master_fingerprint)
    elif base_path.is_file():
        current = read_data_workbook(base_path)
    else:
        current = empty_time_frame(str(window_start.date()), str(window_start.date())).drop(columns=["时点序号"]).iloc[:0]

    original_rows = len(current)
    current = trim_master_frame(current, window_start, window_end)
    truncated = len(current) != original_rows
    gaps = missing_dates(current, end_date)
    present_dates = set(pd.to_datetime(current["日期"]).dt.date)
    gaps = sorted(set(gaps) | {
        day.date() for day in pd.date_range(window_start, window_end, freq="D")
        if day.date() not in present_dates
    })
    refresh_days = config.get("refreshDays", 7)
    if type(refresh_days) is not int or refresh_days < 0:
        raise ValueError("refreshDays 必须是大于或等于0的整数")
    if master_path.is_file() and refresh_days and not current.empty:
        end = pd.Timestamp(end_date)
        start = max(window_start, end - pd.Timedelta(days=refresh_days - 1))
        gaps = sorted(set(gaps) | {day.date() for day in pd.date_range(start, end, freq="D")})
    if not gaps:
        if not master_path.is_file() or truncated:
            write_large_xlsx(current, master_path, "整合数据", format_source=master_path if master_fingerprint is not None else base_path,
                             expected_source=master_fingerprint)
        return {
            "master": master_path.resolve(),
            "requested_dates": [],
            "updated": truncated,
        }

    # Fetch bounded intervals in one session, then publish once. Existing values
    # survive because merge_data_frames takes the latest non-empty value per field.
    start = min(gaps).isoformat()
    end = max(gaps).isoformat()
    with GDFireClient() as client:
        client.login(str(config["username"]), str(config["password"]))
        increment = fetch_increment(client, start, end)

    merged = trim_master_frame(merge_data_frames(current, increment), window_start, window_end)
    write_large_xlsx(merged, master_path, "整合数据", format_source=master_path, expected_source=master_fingerprint)
    present_dates = set(pd.to_datetime(merged["日期"]).dt.date)
    remaining = sorted(set(missing_dates(merged, end_date)) | {
        day.date() for day in pd.date_range(window_start, window_end, freq="D")
        if day.date() not in present_dates
    })
    return {
        "master": master_path.resolve(),
        "requested_dates": [value.isoformat() for value in gaps],
        "remaining_missing_dates": [value.isoformat() for value in remaining],
        "updated": True,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="补齐广东电价数据总表")
    parser.add_argument("--date", help="运行日 D，默认今天，格式 YYYY-MM-DD")
    parser.add_argument("--config", type=Path, default=CONFIG_PATH)
    parser.add_argument("--master-workbook", type=Path, help="指定数据总表，覆盖模块配置")
    args = parser.parse_args()
    print(
        json.dumps(
            update_master_workbook(
                run_date=args.date, config_path=args.config, master_workbook=args.master_workbook
            ),
            ensure_ascii=False,
            indent=2,
            default=str,
        )
    )


if __name__ == "__main__":
    main()
