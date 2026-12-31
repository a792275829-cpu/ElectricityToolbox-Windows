"""WPS configuration format shared by desktop and Tk; no browser or GUI imports."""
from __future__ import annotations
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any
CONFIG_EXPORT_SCHEMA = "wps_excel_to_kdocs_config_export"
CONFIG_EXPORT_VERSION = 1
BROWSER_MODES = ("managed_cdp", "cdp")
DEFAULT_BROWSER_MODE = "managed_cdp"


def normalize_browser_mode(value: Any) -> str:
    """Keep supported connection modes; retired ones fall back to the default."""
    mode = str(value or "").strip()
    return mode if mode in BROWSER_MODES else DEFAULT_BROWSER_MODE


def normalize_document_titles(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {url.strip(): title.strip() for url, title in value.items()
            if isinstance(url, str) and url.strip() and isinstance(title, str) and title.strip()}

def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]

def _region_config_from_dict(row: dict[str, Any]) -> dict[str, str]:
    return {
        "source_sheet": str(row.get("source_sheet", "")),
        "source_start": str(row.get("source_start", "")),
        "source_end": str(row.get("source_end", "")),
        "target_sheet": str(row.get("target_sheet", "")),
        "target_start": str(row.get("target_start", "")),
        "target_end": str(row.get("target_end", "")),
    }

def _document_config_from_dict(row: dict[str, Any]) -> dict[str, Any]:
    regions = [
        _region_config_from_dict(region)
        for region in row.get("regions", [])
        if isinstance(region, dict)
    ]
    name = str(row.get("name", "")).strip() or Path(str(row.get("local_file", ""))).stem or "未命名配置"
    source_type = str(row.get("source_type", "excel")).strip() or "excel"
    if source_type not in {"excel", "kdocs"}:
        source_type = "excel"
    return {
        "name": name,
        "source_type": source_type,
        "source_url": str(row.get("source_url", "")),
        "kdocs_url": str(row.get("kdocs_url", "")),
        "local_file": str(row.get("local_file", "")),
        "regions": regions,
    }

def normalize_runtime_config(data: dict[str, Any]) -> dict[str, Any]:
    documents = data.get("configs")
    if not isinstance(documents, list):
        documents = legacy_documents(data)
    config = {
        "overwrite": True,
        "recent_urls": _string_list(data.get("recent_urls", [])),
        "browser_mode": normalize_browser_mode(data.get("browser_mode")),
        "cdp_url": str(data.get("cdp_url", "http://127.0.0.1:9222") or "http://127.0.0.1:9222"),
        "configs": [
            _document_config_from_dict(row)
            for row in documents
            if isinstance(row, dict)
        ],
    }
    titles = normalize_document_titles(data.get("document_titles"))
    if titles:
        config["document_titles"] = titles
    return config


def parse_start_cell(cell: str) -> tuple[int, int]:
    # Form validation and saved-region summaries must not initialize NumPy via
    # openpyxl. Keep the same A..ZZZ, absolute-reference and positive-row rules.
    match = re.fullmatch(r"\$?([A-Z]{1,3})\$?(\d+)", cell.strip().upper())
    if match is None or int(match[2]) == 0:
        raise ValueError(f"无效的单元格地址：{cell}")
    column = 0
    for letter in match[1]:
        column = column * 26 + ord(letter) - ord('A') + 1
    return int(match[2]), column


def get_column_letter(column: int) -> str:
    if not 1 <= column <= 18278:
        raise ValueError(f"无效的列编号：{column}")
    letters = []
    while column:
        column, remainder = divmod(column - 1, 26)
        letters.append(chr(ord('A') + remainder))
    return ''.join(reversed(letters))


def normalize_cell_address(cell: str) -> str:
    row, col = parse_start_cell(cell)
    return f"{get_column_letter(col)}{row}"


def range_from_cells(start_cell: str, end_cell: str) -> str:
    start_row, start_col = parse_start_cell(start_cell)
    end_row, end_col = parse_start_cell(end_cell)
    if end_row < start_row or end_col < start_col:
        raise ValueError(f"结束单元格不能位于起始单元格的上方或左侧：{start_cell} → {end_cell}")
    return f"{get_column_letter(start_col)}{start_row}:{get_column_letter(end_col)}{end_row}"


def range_shape(start_cell: str, end_cell: str) -> tuple[int, int]:
    start_row, start_col = parse_start_cell(start_cell)
    end_row, end_col = parse_start_cell(end_cell)
    if end_row < start_row or end_col < start_col:
        raise ValueError(f"结束单元格不能位于起始单元格的上方或左侧：{start_cell} → {end_cell}")
    return end_row - start_row + 1, end_col - start_col + 1


def split_range(range_text: str) -> tuple[str, str]:
    text = range_text.strip()
    if ":" not in text:
        cell = normalize_cell_address(text)
        return cell, cell
    start, end = text.split(":", 1)
    return normalize_cell_address(start), normalize_cell_address(end)


def target_range_from_start(start_cell: str, rows: int, cols: int) -> str:
    start_row, start_col = parse_start_cell(start_cell)
    end_row = start_row + rows - 1
    end_col = start_col + cols - 1
    return f"{get_column_letter(start_col)}{start_row}:{get_column_letter(end_col)}{end_row}"


def legacy_documents(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Migrate the original flat mappings in memory; never rewrite the source."""
    grouped = {}
    for mapping in data.get("mappings", []):
        if not isinstance(mapping, dict):
            continue
        region = _region_config_from_dict(mapping)
        if "source_range" in mapping and ("source_start" not in mapping or "source_end" not in mapping):
            region["source_start"], region["source_end"] = split_range(mapping["source_range"])
        if not region["target_end"] and region["target_start"] and "source_range" in mapping:
            rows, cols = range_shape(*split_range(mapping["source_range"]))
            _, region["target_end"] = split_range(target_range_from_start(region["target_start"], rows, cols))
        key = (mapping.get("kdocs_url") or data.get("kdocs_url", ""), mapping.get("local_file") or data.get("excel_path", ""),
               mapping.get("source_type", "excel"), mapping.get("source_url", ""))
        if key not in grouped:
            grouped[key] = dict(name=Path(key[1]).stem or f"配置 {len(grouped) + 1}", kdocs_url=key[0], local_file=key[1],
                                source_type=key[2], source_url=key[3], regions=[])
        grouped[key]["regions"].append(region)
    return list(grouped.values())

def _config_without_document_locations(data: dict[str, Any]) -> dict[str, Any]:
    config = normalize_runtime_config(data)
    config["recent_urls"] = []
    config.pop("document_titles", None)
    for document in config["configs"]:
        document.update(source_url="", kdocs_url="", local_file="")
    return config


def build_config_export(runtime_config: dict[str, Any], exported_at: str | None = None) -> dict[str, Any]:
    export_time = exported_at or datetime.now().replace(microsecond=0).isoformat()
    return {
        "schema": CONFIG_EXPORT_SCHEMA,
        "version": CONFIG_EXPORT_VERSION,
        "exported_at": export_time,
        **_config_without_document_locations(runtime_config),
    }

def runtime_config_from_export_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("schema") != CONFIG_EXPORT_SCHEMA:
        raise ValueError("无法识别此配置文件，请选择由本工具导出的配置。")
    if payload.get("version") != CONFIG_EXPORT_VERSION:
        raise ValueError(f"暂不支持此配置文件版本：{payload.get('version')!r}")
    runtime_config = _config_without_document_locations(payload)
    if not runtime_config["configs"]:
        raise ValueError("配置文件中没有可导入的写入配置。")
    return runtime_config

def load_config_export(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"配置文件格式有误，无法读取：{exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("配置文件结构有误，请重新导出后再导入。")
    return runtime_config_from_export_payload(payload)

def save_config_export(path: Path, runtime_config: dict[str, Any]) -> None:
    path.write_text(
        json.dumps(build_config_export(runtime_config), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
