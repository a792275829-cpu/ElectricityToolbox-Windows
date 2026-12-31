"""Market template engine adapter: existing style definitions, native ZIP/XML."""
from datetime import date, datetime, time, timedelta
from tempfile import TemporaryFile
from xml.etree import ElementTree
from zipfile import ZipFile

from openpyxl.compat.strings import safe_string
from openpyxl.reader.excel import ExcelReader
from openpyxl.styles.stylesheet import write_stylesheet
from openpyxl.utils.datetime import to_excel
from openpyxl.xml.constants import SHEET_MAIN_NS
from openpyxl.xml.functions import SubElement, fromstring, tostring

from shared.native import workbook as native


_ROW = f"{{{SHEET_MAIN_NS}}}row"
_CELL = f"{{{SHEET_MAIN_NS}}}c"
_FORMULA = f"{{{SHEET_MAIN_NS}}}f"
_VALUE = f"{{{SHEET_MAIN_NS}}}v"


def _worksheet_parts(reader):
    reader.read_manifest()
    reader.read_workbook()
    return {
        sheet.name: relation.target for sheet, relation in reader.parser.find_sheets()
        if relation.Type.endswith("/worksheet")
    }


def verify_market_row_heights(path, row_heights):
    reader = ExcelReader(path, read_only=True)
    try:
        parts = _worksheet_parts(reader)
        for sheet, heights in row_heights.items():
            pending = {str(row): height for row, height in heights.items()}
            with reader.archive.open(parts[sheet]) as source:
                for _, element in ElementTree.iterparse(source):
                    if element.tag == _ROW and (row := element.get("r")) in pending:
                        raw_height = element.get("ht")
                        height = float(raw_height) if raw_height is not None else None
                        if height != pending.pop(row):
                            raise RuntimeError(f"市场表保存后回读行高不一致：{sheet} 第 {row} 行")
                        if not pending:
                            break
                    element.clear()
            if pending:
                raise RuntimeError(f"市场表保存后缺少接续日期行：{sheet}")
    finally:
        reader.archive.close()


def _read_formula_caches(source, sheet, expected_cells):
    caches = {}
    for _, element in ElementTree.iterparse(source):
        if element.tag == _CELL:
            ref = element.get("r")
            cached = element.findtext(_VALUE)
            if ((sheet, ref) not in expected_cells and cached is not None
                    and element.find(_FORMULA) is not None):
                caches[ref] = (element.get("t", "n"), cached)
            element.clear()
        elif element.tag == _ROW:
            element.clear()
    return caches


def _restore_formula_caches(data, caches, shared_strings):
    if not caches:
        return data
    ElementTree.register_namespace("", SHEET_MAIN_NS)
    root = fromstring(data)
    for cell in root.iter(_CELL):
        original = caches.get(cell.get("r"))
        if original is None or cell.find(_FORMULA) is None:
            continue
        kind, cached = original
        if kind == "s" and cached:
            kind, cached = "str", shared_strings[int(cached)]
        value = cell.find(_VALUE)
        if value is None:
            value = SubElement(cell, _VALUE)
        cell.set("t", kind)
        value.text = cached
    return tostring(root)


def save_extended_market_workbook(workbook, original, destination, expected_cells):
    """Preserve unchanged formula caches when the Python writer is selected."""
    source = ExcelReader(original, read_only=True)
    try:
        parts = _worksheet_parts(source)
        source.read_strings()
        with TemporaryFile() as staged:
            workbook.save(staged)
            generated = ExcelReader(staged, read_only=True)
            try:
                sheets = {part: sheet for sheet, part in _worksheet_parts(generated).items()}
                with ZipFile(destination, "w") as output:
                    for entry in generated.archive.infolist():
                        data = generated.archive.read(entry)
                        sheet = sheets.get(entry.filename)
                        if sheet in parts:
                            with source.archive.open(parts[sheet]) as old_sheet:
                                caches = _read_formula_caches(old_sheet, sheet, expected_cells)
                            data = _restore_formula_caches(data, caches, source.shared_strings)
                        output.writestr(entry, data)
            finally:
                generated.archive.close()
    finally:
        source.archive.close()


def save_market_workbook(workbook, original, destination, expected_cells, *, row_heights=None):
    capability = {"require_row_heights": True} if row_heights else {}
    if not native.transaction_available(**capability):
        return False
    changes = {}
    for sheet_name, coordinate in expected_cells:
        cell = workbook[sheet_name][coordinate]
        value = cell.value
        if value is None:
            kind, encoded = "null", None
        elif isinstance(value, bool):
            kind, encoded = "b", value
        elif isinstance(value, (datetime, date, time, timedelta)):
            if workbook.iso_dates:
                return False  # Preserve the existing ISO-date template engine.
            kind, encoded = "n", safe_string(to_excel(value, workbook.epoch))
        elif cell.data_type == "f":
            if not isinstance(value, str):
                return False  # Array/data-table formula objects stay in their engine.
            kind, encoded = "f", value[1:]
        elif cell.data_type == "e":
            return False  # Complex error-cell templates retain their engine.
        elif isinstance(value, str):
            kind, encoded = "inlineStr", value
        else:
            kind, encoded = "n", safe_string(value)
        # Accessing style_id registers styles newly inherited from another row.
        changes.setdefault(sheet_name, {})[coordinate] = dict(kind=kind, value=encoded, style_id=cell.style_id)
    styles = tostring(write_stylesheet(workbook))
    options = {"row_heights": row_heights} if row_heights else {}
    result = native.patch_package(original, destination, {}, typed_changes=changes,
                                  replace_parts={"xl/styles.xml": styles}, **options)
    return result is not None
