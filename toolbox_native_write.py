"""Native sheet-data serialization with openpyxl's unchanged style/package XML."""
import os
import threading
import warnings
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZIP_DEFLATED

from openpyxl import Workbook
from openpyxl.cell._writer import _set_attributes
from openpyxl.compat.strings import safe_string
from openpyxl.drawing.spreadsheet_drawing import SpreadsheetDrawing
from openpyxl.worksheet._writer import WorksheetWriter
from openpyxl.writer.excel import ExcelWriter

from toolbox_native_excel import backend_mode, native_binary, call

_DEFAULT_CALL = call
_OPS_CACHE: dict[tuple[str, int, int], tuple[str, ...]] = {}
_OPS_CACHE_LOCK = threading.Lock()


def _native_operations(binary):
    if call is _DEFAULT_CALL:
        try:
            st = Path(binary).stat()
            key = (str(binary), st.st_size, st.st_mtime_ns)
        except OSError:
            key = None
        if key is not None:
            with _OPS_CACHE_LOCK:
                cached = _OPS_CACHE.get(key)
            if cached is not None:
                return cached
        ops = tuple(call(binary, "capabilities", "").get("operations", []))
        if key is not None:
            with _OPS_CACHE_LOCK:
                _OPS_CACHE[key] = ops
        return ops
    return tuple(call(binary, "capabilities", "").get("operations", []))


class SkeletonWriter(WorksheetWriter):
    def write_rows(self):
        xf = self.xf.send(True)
        with xf.element("sheetData"):
            pass
        self.xf.send(None)


@contextmanager
def _workbook_archive(path):
    target = Path(path)
    with TemporaryDirectory(prefix=".toolbox-xlsx-", dir=target.parent) as directory:
        temporary = Path(directory) / target.name
        with ZipFile(temporary, "w", ZIP_DEFLATED, allowZip64=True) as archive:
            yield archive
        os.replace(temporary, target)


def _unsupported_workbook(workbook):
    if workbook.write_only or workbook.read_only:
        return "Rust 写表需要普通工作簿"
    for sheet in workbook.worksheets:
        if sheet._charts or sheet._images or sheet._tables or sheet._pivots or sheet.legacy_drawing:
            return "复杂工作簿使用原 Python 写入"
        for cell in sheet._cells.values():
            if cell._comment or cell.hyperlink or (
                cell.value is not None and not isinstance(cell.value, (str, int, float, bool))
            ):
                return "特殊单元格使用 Python 写入"
    return None


def save_workbook(workbook, path):
    mode = backend_mode()
    binary = native_binary() if mode != "python" else None
    if not isinstance(workbook, Workbook) or mode == "python" or (binary is None and mode == "auto"):
        return workbook.save(path)
    if binary is None:
        raise RuntimeError("未安装 Rust 写表后端")
    if reason := _unsupported_workbook(workbook):
        if mode == "rust":
            raise ValueError(reason)
        warnings.warn(f"Rust 写表不可用，改用 Python: {reason}", RuntimeWarning)
        return workbook.save(path)
    prepared = {}
    writers = []
    try:
        for ws in workbook.worksheets:
            writer = SkeletonWriter(ws)
            writers.append(writer)
            writer.write_top()
            rows = []
            for row_number, cells in writer.rows():
                attrs = {"r": str(row_number)}
                attrs.update(dict(ws.row_dimensions.get(row_number, {})))
                row = []
                for cell in cells:
                    if cell._value is None and not cell.has_style:
                        continue
                    value, cell_attrs = _set_attributes(cell, cell.has_style)
                    if value is not None:
                        value = str(value)[1:] if cell.data_type == "f" else safe_string(value)
                    row.append(dict(attrs=cell_attrs, value=value, kind=cell.data_type))
                rows.append(dict(attrs=attrs, cells=row))
            writer.write_rows()
            writer.write_tail()
            writer.close()
            prepared[id(ws)] = (writer, dict(path=writer.out, rows=rows))
        response = call(binary, "sheet_data", "", payload=[item[1] for item in prepared.values()])
        if response.get("written") is not True:
            raise ValueError("Rust 写表未确认完成")
        class NativeExcelWriter(ExcelWriter):
            def write_worksheet(self, ws):
                ws._drawing = SpreadsheetDrawing()
                writer = prepared[id(ws)][0]
                ws._rels = writer._rels
                self._archive.write(writer.out, ws.path[1:])
                self.manifest.append(ws)
        with _workbook_archive(path) as archive:
            NativeExcelWriter(workbook, archive).write_data()
    finally:
        for writer in writers:
            try:
                writer.close()
            except Exception:
                pass
            if os.path.exists(writer.out):
                writer.cleanup()


def read_table_layout(path, preferred="整合数据"):
    """Read only two rows plus column metadata, never instantiate historical cells."""
    from copy import copy
    from xml.etree.ElementTree import iterparse
    from openpyxl.cell.cell import Cell
    from openpyxl.reader.excel import ExcelReader
    from openpyxl.styles.stylesheet import apply_stylesheet
    from openpyxl.worksheet._read_only import ReadOnlyWorksheet

    class HeaderSheet(ReadOnlyWorksheet):
        def _get_size(self):
            # openpyxl's dimension probe otherwise reads all of sheetData when
            # the optional dimension element is absent. Only two rows are needed.
            pass

    reader = ExcelReader(path, read_only=True, data_only=False, keep_links=False)
    try:
        reader.read_manifest()
        reader.read_strings()
        reader.read_workbook()
        workbook = reader.wb
        apply_stylesheet(reader.archive, workbook)
        sheets = [(descriptor, relation) for descriptor, relation in reader.parser.find_sheets()
                  if "chartsheet" not in relation.Type and relation.target in reader.valid_files]
        descriptor, relation = next((item for item in sheets if item[0].name == preferred), sheets[0])
        sheet = HeaderSheet(workbook, descriptor.name, relation.target, reader.shared_strings)
        widths = {}
        with workbook._archive.open(sheet._worksheet_path) as source:
            for event, element in iterparse(source, events=("start",)):
                tag = element.tag.rsplit("}", 1)[-1]
                if tag == "sheetData":
                    break
                if tag == "col":
                    # Match ColumnDimension's keyed lookup, including grouped columns.
                    widths[int(element.attrib["min"])] = float(element.attrib.get("width", 13))
        rows = list(sheet.iter_rows(min_row=1, max_row=2))
        layout = {}
        for index, cell in enumerate(rows[0], 1):
            if cell.value is None:
                continue
            def style(source):
                result = {name: copy(getattr(source, name)) for name in (
                    "font", "fill", "border", "alignment", "protection", "number_format")}
                array = getattr(source, "style_array", getattr(source, "_style", None))
                for name in ("quotePrefix", "pivotButton"):
                    result[name] = bool(getattr(array, name, False))
                return result
            data_cell = rows[1][index - 1] if index <= len(rows[1]) else None
            if not hasattr(data_cell, "style_array"):
                data_cell = Cell(sheet, row=2, column=index)
            layout[str(cell.value)] = {
                "width": widths.get(index, 13),
                "header_style": style(cell), "data_style": style(data_cell),
            }
        return layout
    finally:
        reader.archive.close()


def apply_table_style(cell, style):
    for name, value in style.items():
        setattr(cell, name, value)


def save_frame(frame, path, sheet_name, layout):
    """Write a fresh dataframe table through a bounded-memory native XML stream.

    Returns False when the native writer is unavailable before writing; the caller retains
    its original streaming writer and atomic replacement policy.
    """
    import json
    import struct
    from datetime import date, datetime, time, timedelta
    import numpy as np
    import pandas as pd
    from openpyxl.cell.cell import Cell, ERROR_CODES, ILLEGAL_CHARACTERS_RE
    from openpyxl.utils import get_column_letter
    from openpyxl.utils.datetime import CALENDAR_WINDOWS_1900, to_excel, time_to_days, timedelta_to_days

    mode = backend_mode()
    if mode == "python":
        return False
    binary = native_binary()
    if binary is None:
        if mode == "rust":
            raise RuntimeError("未安装 Rust 写表后端")
        return False
    writers = []
    write_started = False
    try:
        ops = _native_operations(binary)
        use_binary = "write_frame_bin" in ops
        if not use_binary and "write_frame" not in ops:
            raise ValueError("Rust 后端不支持流式表格写入")
        book = Workbook()
        sheet = book.active
        sheet.title = sheet_name
        sheet.freeze_panes = "A2"
        # Register one style per column/type, rather than one Cell per data value.
        samples = {}

        def style_for(column, header, kind, sample_value):
            key = (column, header, kind)
            style_id = samples.get(key)
            if style_id is None:
                cell = Cell(sheet, row=1 if header else 2, column=column + 1, value=sample_value)
                column_layout = layout.get(str(frame.columns[column]))
                if column_layout:
                    apply_table_style(cell, column_layout["header_style" if header else "data_style"])
                style_id = cell.style_id
                samples[key] = style_id
            return style_id

        def encode(value, column, header=False):
            if pd.isna(value):
                value = None
            if isinstance(value, pd.Timestamp):
                value = value.to_pydatetime()
            if isinstance(value, str):
                value = ILLEGAL_CHARACTERS_RE.sub("", value)[:32767]
            kind = ("datetime" if isinstance(value, datetime) else
                    "date" if isinstance(value, date) else
                    "time" if isinstance(value, time) else
                    "timedelta" if isinstance(value, timedelta) else
                    "bool" if isinstance(value, (bool, np.bool_)) else
                    "str" if isinstance(value, str) else "number")
            style_id = style_for(column, header, kind, value)
            if value is None:
                return ["n", "", style_id] if style_id else None
            if kind in ("datetime", "date", "time", "timedelta"):
                if kind == "time":
                    value = time_to_days(value)
                elif kind == "timedelta":
                    value = timedelta_to_days(value)
                else:
                    value = to_excel(value, book.epoch)
            if isinstance(value, str):
                if value.startswith("=") and len(value) > 1:
                    return ["n", value[1:], style_id, True]
                return ["e" if value in ERROR_CODES else "inlineStr", value, style_id]
            return ["b" if kind == "bool" else "n", safe_string(value), style_id]

        def pack_tagged(buf, value, column, header=False):
            if pd.isna(value):
                value = None
            if isinstance(value, pd.Timestamp):
                value = value.to_pydatetime()
            if isinstance(value, str):
                value = ILLEGAL_CHARACTERS_RE.sub("", value)[:32767]
            kind = ("datetime" if isinstance(value, datetime) else
                    "date" if isinstance(value, date) else
                    "time" if isinstance(value, time) else
                    "timedelta" if isinstance(value, timedelta) else
                    "bool" if isinstance(value, (bool, np.bool_)) else
                    "str" if isinstance(value, str) else "number")
            style_id = style_for(column, header, kind, value)
            if value is None:
                if style_id:
                    buf.write(struct.pack("<BI", 7, style_id))
                else:
                    buf.write(b"\x00")
                return
            if kind in ("datetime", "date", "time", "timedelta"):
                if kind == "time":
                    value = float(time_to_days(value))
                elif kind == "timedelta":
                    value = float(timedelta_to_days(value))
                else:
                    value = float(to_excel(value, book.epoch))
                buf.write(struct.pack("<BId", 1, style_id, value))
                return
            if kind == "bool":
                buf.write(struct.pack("<BIB", 3, style_id, 1 if value else 0))
                return
            if isinstance(value, str):
                if value.startswith("=") and len(value) > 1:
                    encoded = value[1:].encode("utf-8")
                    buf.write(struct.pack("<BII", 5, style_id, len(encoded)))
                    buf.write(encoded)
                elif value in ERROR_CODES:
                    encoded = value.encode("utf-8")
                    buf.write(struct.pack("<BII", 6, style_id, len(encoded)))
                    buf.write(encoded)
                else:
                    encoded = value.encode("utf-8")
                    buf.write(struct.pack("<BII", 4, style_id, len(encoded)))
                    buf.write(encoded)
                return
            if isinstance(value, (int, np.integer)) and -9223372036854775808 <= int(value) <= 9223372036854775807:
                buf.write(struct.pack("<BIq", 2, style_id, int(value)))
            else:
                buf.write(struct.pack("<BId", 1, style_id, float(value)))

        def write_skeleton_file():
            for i, column in enumerate(frame.columns, 1):
                if str(column) in layout:
                    sheet.column_dimensions[get_column_letter(i)].width = layout[str(column)]["width"]
            writer = SkeletonWriter(sheet)
            writers.append(writer)
            writer.write_top()
            writer.write_rows()
            writer.write_tail()
            writer.close()
            # Match openpyxl write_only: omit dimensions instead of advertising
            # the empty skeleton's A1:A1 or truncating future streaming reads.
            xml = Path(writer.out).read_text(encoding="utf-8")
            xml = xml.replace('<dimension ref="A1:A1"/>', "", 1)
            Path(writer.out).write_text(xml, encoding="utf-8")
            return writer

        if use_binary:
            nrows, ncols = len(frame), len(frame.columns)
            target = Path(path)
            _DAY_NS = 86_400_000_000_000
            _EXCEL_1900_CUTOFF_NS = pd.Timestamp("1900-03-01").value
            with TemporaryDirectory(prefix=".toolbox-xlsx-", dir=target.parent) as directory:
                dir_path = Path(directory)
                bin_path = dir_path / "frame.tbf"
                with bin_path.open("wb") as out:
                    out.write(b"TBF1")
                    out.write(struct.pack("<II", nrows, ncols))
                    for col_idx, col_name in enumerate(frame.columns):
                        pack_tagged(out, col_name, col_idx, True)
                    for col_idx in range(ncols):
                        series = frame.iloc[:, col_idx]
                        dtype = series.dtype
                        if pd.api.types.is_datetime64_any_dtype(dtype) and getattr(dtype, "tz", None) is None and book.epoch == CALENDAR_WINDOWS_1900:
                            ns = series.astype("datetime64[ns]").to_numpy(dtype=np.int64, copy=False)
                            nat = ns == np.iinfo(np.int64).min
                            valid_ns = ns[~nat]
                            if valid_ns.size == 0 or int(valid_ns.min()) >= _EXCEL_1900_CUTOFF_NS:
                                days = (ns // _DAY_NS) + 25569
                                rem = ns % _DAY_NS
                                vals = days.astype(np.float64) + (rem.astype(np.float64) / float(_DAY_NS))
                                if nat.any():
                                    vals = np.where(nat, np.nan, vals)
                                vals = np.ascontiguousarray(vals, dtype="<f8")
                                date_style = style_for(col_idx, False, "datetime", datetime(2000, 1, 1))
                                null_style = style_for(col_idx, False, "number", None)
                                out.write(struct.pack("<BII", 1, date_style, null_style))
                                out.write(vals.tobytes())
                                continue
                        if isinstance(dtype, np.dtype) and np.issubdtype(dtype, np.floating):
                            vals = np.ascontiguousarray(series.to_numpy(dtype=np.float64, copy=False), dtype="<f8")
                            num_style = style_for(col_idx, False, "number", 0.0)
                            out.write(struct.pack("<BII", 1, num_style, num_style))
                            out.write(vals.tobytes())
                            continue
                        if isinstance(dtype, np.dtype) and np.issubdtype(dtype, np.signedinteger):
                            vals = np.ascontiguousarray(series.to_numpy(dtype=np.int64, copy=False), dtype="<i8")
                            num_style = style_for(col_idx, False, "number", 0)
                            out.write(struct.pack("<BI", 2, num_style))
                            out.write(vals.tobytes())
                            continue
                        if isinstance(dtype, np.dtype) and dtype == np.bool_:
                            vals = np.ascontiguousarray(series.to_numpy(dtype=np.uint8, copy=False), dtype="u1")
                            bool_style = style_for(col_idx, False, "bool", True)
                            out.write(struct.pack("<BI", 3, bool_style))
                            out.write(vals.tobytes())
                            continue
                        if dtype == object or isinstance(dtype, (pd.StringDtype, pd.CategoricalDtype)):
                            codes, uniques = pd.factorize(series, sort=False)
                            uniques_list = uniques.tolist()
                            if all(type(u) is str for u in uniques_list):
                                str_style = style_for(col_idx, False, "str", "")
                                null_style = style_for(col_idx, False, "number", None)
                                out.write(struct.pack("<BII", 4, null_style, len(uniques_list)))
                                for u in uniques_list:
                                    cleaned = ILLEGAL_CHARACTERS_RE.sub("", u)[:32767]
                                    if cleaned.startswith("=") and len(cleaned) > 1:
                                        encoded = cleaned[1:].encode("utf-8")
                                        out.write(struct.pack("<BII", 5, str_style, len(encoded)))
                                        out.write(encoded)
                                    elif cleaned in ERROR_CODES:
                                        encoded = cleaned.encode("utf-8")
                                        out.write(struct.pack("<BII", 6, str_style, len(encoded)))
                                        out.write(encoded)
                                    else:
                                        encoded = cleaned.encode("utf-8")
                                        out.write(struct.pack("<BII", 4, str_style, len(encoded)))
                                        out.write(encoded)
                                codes_arr = np.ascontiguousarray(codes, dtype="<i4")
                                out.write(codes_arr.tobytes())
                                continue
                        # Mixed/fallback column: exact cell-by-cell tagging.
                        out.write(b"\x05")
                        for value in series.tolist():
                            pack_tagged(out, value, col_idx, False)

                writer = write_skeleton_file()
                template_zip = dir_path / "template.xlsx"
                output_tmp = dir_path / target.name

                class TemplateWriter(ExcelWriter):
                    def write_worksheet(self, ws):
                        ws._drawing = SpreadsheetDrawing()
                        ws._rels = writer._rels
                        self._archive.write(writer.out, ws.path[1:])
                        self.manifest.append(ws)

                with ZipFile(template_zip, "w", ZIP_DEFLATED, allowZip64=True) as archive:
                    TemplateWriter(book, archive).write_data()

                write_started = True
                response = call(
                    binary,
                    "write_frame_bin",
                    "",
                    payload=dict(
                        template_zip=str(template_zip),
                        sheet_entry=sheet.path[1:],
                        bin_path=str(bin_path),
                        output_path=str(output_tmp),
                    ),
                )
                if response.get("written") is not True or response.get("rows") != nrows + 1:
                    raise ValueError("Rust 流式写入行数不匹配")
                os.replace(output_tmp, target)
            return True

        with TemporaryDirectory(prefix="toolbox-table-") as directory:
            rows_path = Path(directory) / "rows.jsonl"
            with rows_path.open("w", encoding="utf-8") as rows_file:
                rows_file.write(json.dumps([encode(column, i, True) for i, column in enumerate(frame.columns)], ensure_ascii=False) + "\n")
                for row in frame.itertuples(index=False, name=None):
                    rows_file.write(json.dumps([encode(value, i) for i, value in enumerate(row)], ensure_ascii=False) + "\n")
            writer = write_skeleton_file()
            write_started = True
            response = call(binary, "write_frame", "", payload=dict(path=writer.out, rows_path=str(rows_path)))
            if response.get("written") is not True or response.get("rows") != len(frame) + 1:
                raise ValueError("Rust 流式写入行数不匹配")
            class TableWriter(ExcelWriter):
                def write_worksheet(self, ws):
                    ws._drawing = SpreadsheetDrawing()
                    ws._rels = writer._rels
                    self._archive.write(writer.out, ws.path[1:])
                    self.manifest.append(ws)
            with _workbook_archive(path) as archive:
                TableWriter(book, archive).write_data()
        return True
    except Exception as exc:
        if mode == "rust" or write_started:
            raise
        warnings.warn(f"Rust 流式写表不可用，改用 Python: {exc}", RuntimeWarning)
        return False
    finally:
        for writer in writers:
            try:
                writer.close()
            except Exception:
                pass
            if os.path.exists(writer.out):
                writer.cleanup()
