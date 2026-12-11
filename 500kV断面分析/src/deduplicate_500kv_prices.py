from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Iterable

if __package__ in (None, ""):
    sys.path.append(str(Path(__file__).resolve().parents[1]))

from src.analyze_500kv_section_gaps import normalize_price_node_name, _native_invoke, price_node_voltage

from src.price_xlsx_backend import PriceWorkbook, open_price_workbooks
from src.classify_500kv_nodes import topology_inventory
from toolbox_storage import save_office_atomic


TIME_HEADER_RE = re.compile(r"^\d{2}:\d{2}$")
TRAILING_HASH_BRANCH_RE = re.compile(r"\s*#\d+[A-Za-z]?\s*$")
TRAILING_KV_BRANCH_RE = re.compile(r"((?:500|220)\s*[_-]?\s*k\s*v)\d+[A-Za-z]?\s*$", re.IGNORECASE)
KV_TEXT_RE = re.compile(r"(?P<voltage>500|220)\s*[_-]?\s*k\s*v", re.IGNORECASE)
DEFAULT_TOPOLOGY_PATH = Path(__file__).resolve().parents[1] / "500kV节点拓扑.md"


@dataclass(frozen=True)
class ProcessResult:
    input_path: Path
    output_path: Path
    kept_rows: int
    removed_rows: int
    processed_sheets: int
    cleaned: object | None = field(default=None, repr=False, compare=False)


def normalize_node_name(name: object) -> str:
    text = "" if name is None else str(name).strip()
    text = TRAILING_HASH_BRANCH_RE.sub("", text).strip()
    text = TRAILING_KV_BRANCH_RE.sub(r"\1", text).strip()
    return KV_TEXT_RE.sub(lambda match: f"{match.group('voltage')}kV", text).strip()


def default_output_path(input_path: Path) -> Path:
    return input_path.with_name(f"{input_path.stem}_500kV去重{input_path.suffix}")


def load_topology_nodes(topology_path: Path) -> list[str]:
    nodes, _ = topology_inventory(Path(topology_path))
    return sorted(nodes)


def match_topology_node(node_name: object, topology_nodes: Iterable[str]) -> str | None:
    if price_node_voltage(node_name) not in (None, 500):
        return None
    raw_name = "" if node_name is None else str(node_name).strip()
    normalized_name = normalize_price_node_name(node_name)
    topology_nodes = tuple(topology_nodes)
    exact_matches = [node for node in topology_nodes if normalize_price_node_name(node) == normalized_name]
    if exact_matches:
        return sorted(exact_matches, key=lambda node: (-len(node), node))[0]

    contained_matches = [node for node in topology_nodes if node in raw_name]
    if contained_matches:
        return sorted(contained_matches, key=lambda node: (-len(node), node))[0]
    return None


def process_many(
    input_paths: Iterable[Path],
    topology_path: Path | None = None,
) -> list[ProcessResult]:
    results = []
    for input_path in input_paths:
        input_path = Path(input_path)
        results.append(
            process_workbook(
                input_path,
                default_output_path(input_path),
                topology_path=topology_path,
            )
        )
    return results


def _indexed_topology_matcher(nodes):
    """Normalize each topology node once, preserving exact/longest priority."""
    ordered = sorted(nodes, key=lambda node: (-len(node), node))
    exact = {}
    for node in ordered:
        exact.setdefault(normalize_price_node_name(node), node)
    cache = {}
    def match(name):
        raw = "" if name is None else str(name).strip()
        if raw not in cache:
            if price_node_voltage(name) not in (None, 500):
                cache[raw] = None
                return None
            normalized = normalize_price_node_name(name)
            cache[raw] = exact.get(normalized) or next((node for node in ordered if node in raw), None)
        return cache[raw]
    return match


def process_workbook(
    input_path: Path,
    output_path: Path | None = None,
    topology_path: Path | None = None,
    *, export_workbook: bool = True, return_cleaned: bool = False,
) -> ProcessResult:
    input_path = Path(input_path)
    output_path = Path(output_path) if output_path is not None else default_output_path(input_path)
    topology_nodes = load_topology_nodes(topology_path) if topology_path is not None else None

    source, output = open_price_workbooks(input_path)
    if not export_workbook:
        output.close()
        output = PriceWorkbook(None)

    def finish(kept, removed, count):
        if export_workbook:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(output, PriceWorkbook):
                output.save(output_path)
            else:
                save_office_atomic(output, output_path)
        return ProcessResult(input_path, output_path, kept, removed, count,
                             output if return_cleaned else None)

    try:
        sheets = []
        for sheet in source.worksheets:
            rows = sheet.iter_rows(values_only=True)
            header = next(rows, ())
            columns = _column_map(header)
            if columns is None:
                continue
            sheets.append(dict(name=sheet.title, headers=columns["time_headers"], rows=[
                [_cell(row, columns["node"]), _cell(row, columns["data_item"]),
                 *[_cell(row, i) for i in columns["time_columns"]]]
                for row in rows if not _is_empty_row(row)]))
        # v0.1.31 的母线电压筛选与「明确 500kV 优先于未标注别名」只在 Python
        # 侧实现；Rust dedupe 尚未同步，遇到混合电压标注会算出错误的均价。
        # 数据干净时仍交给 Rust 加速，边界数据回退到下面的 Python 完整逻辑。
        voltages = {
            price_node_voltage(row[0])
            for sheet in sheets for row in sheet["rows"]
        }
        needs_python = (any(v not in (None, 500) for v in voltages)
                        or (500 in voltages and None in voltages))
        native = None if needs_python else _native_invoke(
            "sections", "dedupe", dict(sheets=sheets, nodes=topology_nodes))
        if native is not None:
            if native["kept"] == 0:
                raise ValueError(f"没有找到可输出的500kV节点行: {input_path}")
            for sheet in native["sheets"]:
                target = output.create_sheet(_safe_sheet_title(sheet["name"], output.sheetnames))
                target.append(["节点名称", "数据项", *sheet["headers"]])
                for row in sheet["rows"]:
                    target.append(row)
            return finish(native["kept"], native["removed"], len(sheets))
        match_node = _indexed_topology_matcher(topology_nodes) if topology_nodes is not None else None
        kept_rows = 0
        removed_rows = 0
        processed_sheets = 0
        seen: set[tuple[object, ...]] = set()
        topology_groups: dict[tuple[str, object], dict[str, object]] = {}
        topology_sheet_title: str | None = None
        topology_time_headers: list[str] | None = None

        # Python 回退直接复用首遍已物化的 sheets（rows 已过滤空行、并归一为
        # [node, data_item, *time_values]），避免再用 iter_rows 全表重读一遍。
        for sheet in sheets:
            sheet_title = sheet["name"]
            time_headers = sheet["headers"]
            processed_sheets += 1
            output_rows = []
            for row in sheet["rows"]:
                node_name = row[0]
                data_item = row[1]
                price_values = tuple(row[2:])

                topology_node = (
                    match_node(node_name)
                    if topology_nodes is not None
                    else None
                )
                if topology_nodes is not None:
                    if topology_node is None:
                        removed_rows += 1
                        continue

                    current_time_headers = list(time_headers)
                    if topology_time_headers is None:
                        topology_time_headers = current_time_headers
                        topology_sheet_title = sheet_title
                    elif topology_time_headers != current_time_headers:
                        raise ValueError("包含拓扑节点的工作表分时时间列不一致，无法合并")

                    group_key = (topology_node, _normalize_key_value(data_item))
                    group = topology_groups.get(group_key)
                    if group is None:
                        topology_groups[group_key] = {
                            "node": topology_node,
                            "data_item": data_item,
                            "price_rows": [price_values],
                            "has_500kv": price_node_voltage(node_name) == 500,
                        }
                        kept_rows += 1
                    else:
                        is_500kv = price_node_voltage(node_name) == 500
                        if is_500kv and not group["has_500kv"]:
                            group["price_rows"] = [price_values]
                            group["has_500kv"] = True
                        elif is_500kv == group["has_500kv"]:
                            group["price_rows"].append(price_values)
                        removed_rows += 1
                    continue

                if not _is_500kv_node(node_name):
                    removed_rows += 1
                    continue

                normalized_name = normalize_node_name(node_name)
                dedupe_key = (
                    _normalize_key_value(data_item),
                    *(_normalize_key_value(value) for value in price_values),
                )
                if dedupe_key in seen:
                    removed_rows += 1
                    continue

                seen.add(dedupe_key)
                output_rows.append([normalized_name, data_item, *price_values])
                kept_rows += 1

            if output_rows:
                output_sheet = output.create_sheet(_safe_sheet_title(sheet_title, output.sheetnames))
                output_sheet.append(["节点名称", "数据项", *time_headers])
                for output_row in output_rows:
                    output_sheet.append(output_row)

        if topology_groups:
            output_sheet = output.create_sheet(
                _safe_sheet_title(topology_sheet_title or "500kV节点电价", output.sheetnames)
            )
            output_sheet.append(["节点名称", "数据项", *(topology_time_headers or [])])
            for group in topology_groups.values():
                output_sheet.append(
                    [
                        group["node"],
                        group["data_item"],
                        *_average_price_rows(group["price_rows"]),
                    ]
                )

        if kept_rows == 0:
            raise ValueError(f"没有找到可输出的500kV节点行: {input_path}")

        return finish(kept_rows, removed_rows, processed_sheets)
    finally:
        source.close()
        output.close()


def _column_map(header: tuple[object, ...]) -> dict[str, object] | None:
    cleaned = ["" if value is None else str(value).strip() for value in header]
    try:
        node_index = cleaned.index("节点名称")
        data_item_index = cleaned.index("数据项")
    except ValueError:
        return None

    time_columns = [index for index, value in enumerate(cleaned) if TIME_HEADER_RE.match(value)]
    if not time_columns:
        return None

    return {
        "node": node_index,
        "data_item": data_item_index,
        "time_columns": time_columns,
        "time_headers": [cleaned[index] for index in time_columns],
    }


def _is_500kv_node(value: object) -> bool:
    return price_node_voltage(value) == 500


def _cell(row: tuple[object, ...], index: int) -> object:
    return row[index] if index < len(row) else None


def _is_empty_row(row: tuple[object, ...]) -> bool:
    return all(value is None or str(value).strip() == "" for value in row)


def _normalize_key_value(value: object) -> object:
    if value is None:
        return ""
    if isinstance(value, str):
        text = value.strip()
        try:
            return Decimal(text).normalize()
        except InvalidOperation:
            return text
    if isinstance(value, (int, float, Decimal)):
        return Decimal(str(value)).normalize()
    return str(value).strip()


def _average_price_rows(price_rows: list[tuple[object, ...]]) -> tuple[object, ...]:
    if len(price_rows) == 1:
        return price_rows[0]

    averaged = []
    for values in zip(*price_rows):
        numeric_values = []
        for value in values:
            normalized = _normalize_key_value(value)
            if normalized == "":
                continue
            if not isinstance(normalized, Decimal):
                raise ValueError(f"同一拓扑节点存在无法求平均的分时价格: {value!r}")
            numeric_values.append(normalized)

        if not numeric_values:
            averaged.append(None)
        else:
            averaged.append(float(sum(numeric_values, Decimal()) / len(numeric_values)))
    return tuple(averaged)


def _safe_sheet_title(title: str, existing_titles: list[str]) -> str:
    base = title[:31] or "Sheet"
    if base not in existing_titles:
        return base

    for suffix_number in range(2, 1000):
        suffix = f"_{suffix_number}"
        candidate = f"{base[:31 - len(suffix)]}{suffix}"
        if candidate not in existing_titles:
            return candidate
    raise ValueError(f"无法生成唯一工作表名称: {title}")


def main() -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from toolbox_file_button import FileSelectButton
    from toolbox_log_console import LogConsole

    root = tk.Tk()
    root.title("500kV节点电价去重")
    root.geometry("760x460")

    selected_files: list[Path] = []

    frame = tk.Frame(root, padx=14, pady=14)
    frame.pack(fill=tk.BOTH, expand=True)

    toolbar = tk.Frame(frame)
    toolbar.pack(fill=tk.X)

    status = tk.StringVar(value="未选择文件")
    status_label = tk.Label(frame, textvariable=status, anchor="w")
    status_label.pack(fill=tk.X, pady=(10, 6))

    log = LogConsole(frame, module="500kV节点电价去重", compact=True, show_status=False)
    log.pack(fill=tk.X)

    def write_log(message: str) -> None:
        log.append(message)
        root.update_idletasks()

    def choose_files() -> None:
        paths = filedialog.askopenfilenames(
            title="选择实时节点电价Excel文件",
            filetypes=[("Excel files", "*.xlsx"), ("All files", "*.*")],
        )
        if not paths:
            return
        selected_files.clear()
        selected_files.extend(Path(path) for path in paths)
        status.set(f"已选择 {len(selected_files)} 个文件")
        log.begin()
        for path in selected_files:
            write_log(f"已选择: {path}")

    def process_selected() -> None:
        if not selected_files:
            messagebox.showwarning("未选择文件", "请先选择一个或多个 .xlsx 文件。")
            return

        log.begin()
        write_log("开始处理...")
        success_count = 0
        for path in selected_files:
            try:
                result = process_workbook(path, topology_path=DEFAULT_TOPOLOGY_PATH)
            except Exception as exc:
                write_log(f"失败: {path}")
                write_log(f"  {exc}")
                continue

            success_count += 1
            write_log(f"完成: {result.output_path}")
            write_log(
                f"  保留 {result.kept_rows} 行，删除 {result.removed_rows} 行，处理 {result.processed_sheets} 个工作表"
            )

        status.set(f"处理完成: 成功 {success_count} / {len(selected_files)} 个文件")

    choose_button = FileSelectButton(toolbar, text="选择Excel文件", command=choose_files)
    choose_button.pack(side=tk.LEFT)

    process_button = tk.Button(toolbar, text="开始处理", width=12, command=process_selected)
    process_button.pack(side=tk.LEFT, padx=(8, 0))

    root.mainloop()


if __name__ == "__main__":
    main()
