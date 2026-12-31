"""Offline coverage for the unit-level realtime recap reader.

The 海门 5、6 号机 rows added to the clearing recap also widen the plant's unit
fleet. These tests pin that the reader keeps working while the source workbook
has not yet published the matching per-unit blocks, and that the realtime recap
date is no longer read from a fixed row.
"""

from __future__ import annotations

import sys
import os
from unittest.mock import patch
import tempfile
import unittest
from datetime import date, datetime, time
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parents[1]
ROOT = TOOL_DIR.parents[2]
for entry in (str(ROOT), str(TOOL_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import openpyxl  # noqa: E402

from gd_power_report import realtime_unit_xlsx as MODULE  # noqa: E402

TARGET = date(2026, 11, 8)
TOOLBOX_TEST_TAGS = ()


def unit_block(sheet, base_row: int, unit: str) -> None:
    sheet.cell(base_row, 1, unit)
    for column, label in enumerate(("时刻", "日前出清", "实时出清", "实际上网电量"), 1):
        sheet.cell(base_row + 1, column, label)
    for hour in range(24):
        row = base_row + 3 + hour
        sheet.cell(row, 1, time(hour))
        for column in range(2, 5):
            sheet.cell(row, column, (hour + column) * 0.125)


def unit_workbook(*, extra_haimen_units: tuple[str, ...] = ()) -> "openpyxl.Workbook":
    workbook = openpyxl.Workbook()
    workbook.active.title = "基础信息"
    workbook.active["A2"] = TARGET
    for plant, units in MODULE.EXPECTED_UNITS.items():
        sheet = workbook.create_sheet(plant)
        for index, unit in enumerate(units):
            unit_block(sheet, 1 + index * 30, unit)
    if extra_haimen_units:
        sheet = workbook["海门"]
        start = 1 + len(MODULE.EXPECTED_UNITS["海门"]) * 30
        for index, unit in enumerate(extra_haimen_units):
            unit_block(sheet, start + index * 30, unit)
    return workbook


class RealtimeDateTests(unittest.TestCase):
    def test_recap_date_is_read_from_the_title_not_a_fixed_row(self):
        sheet = openpyxl.Workbook().active
        sheet.title = "新"
        sheet["A6"] = datetime(2026, 11, 8)
        sheet["A6"].number_format = '"分公司日前出清复盘（"yyyy/m/d")"'
        # 日前复盘增加两行后，实时复盘从第 68 行下移到第 74 行；A68 现在是一整点。
        sheet["A68"] = "22:00"
        sheet["A74"] = datetime(2026, 11, 8)
        sheet["A74"].number_format = '"分公司实时出清复盘（"yyyy/m/d")"'
        self.assertEqual(MODULE._realtime_date(sheet.parent, TARGET), TARGET)

    def test_mismatched_recap_date_still_fails(self):
        sheet = openpyxl.Workbook().active
        sheet.title = "新"
        sheet["A74"] = datetime(2026, 11, 7)
        sheet["A74"].number_format = '"分公司实时出清复盘（"yyyy/m/d")"'
        with self.assertRaisesRegex(ValueError, "应为2026-11-08"):
            MODULE._realtime_date(sheet.parent, TARGET)


@unittest.skipUnless(MODULE.native.native_binary(), "build native/price-xlsx first")
class NativeBatchTests(unittest.TestCase):
    def test_auto_reuses_styled_cells_without_transport(self):
        from gd_power_report import workbook_reader

        @MODULE.reuse_workbook_inputs
        def parse(path):
            workbook_reader.load_workbook(path, data_only=True, read_only=False)
            with patch.object(MODULE.native, "call", side_effect=AssertionError("unexpected transport")), \
                    patch.object(workbook_reader, "_load_value_workbook", side_effect=AssertionError("duplicate read")):
                return MODULE.parse_realtime_unit_workbook(path, TARGET)

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "机组.xlsx"
            unit_workbook().save(path)
            with patch.dict(os.environ, TOOLBOX_XLSX_BACKEND="python"):
                expected = MODULE.parse_realtime_unit_workbook(path, TARGET)
            with patch.dict(os.environ, TOOLBOX_XLSX_BACKEND="auto"):
                self.assertEqual(parse(path), expected)

    def check(self, book, failure=None):
        from gd_power_report import workbook_reader
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "机组.xlsx"
            book.save(path)
            original = path.read_bytes()

            def read():
                try:
                    return MODULE.parse_realtime_unit_workbook(path, TARGET)
                except ValueError as exc:
                    return str(exc)

            @MODULE.reuse_workbook_inputs
            def cached():
                workbook_reader.load_workbook(path, data_only=True, read_only=False)
                with patch.object(MODULE, "load_workbook", side_effect=AssertionError("duplicate read")):
                    return read()

            with patch.dict(os.environ, TOOLBOX_XLSX_BACKEND="python"):
                expected = read()
            if failure:
                self.assertIn(failure, expected)
            else:
                self.assertIsInstance(expected, dict)
            with patch.dict(os.environ, TOOLBOX_XLSX_BACKEND="rust"):
                self.assertEqual(read(), expected)
                self.assertEqual(cached(), expected)
            self.assertEqual(path.read_bytes(), original)

    def test_styled_title_and_optional_units_and_reordered_metrics(self):
        book = unit_workbook(extra_haimen_units=("5号机", "6号机"))
        recap = book.create_sheet("新")
        recap["A68"] = date(2026, 11, 6)
        recap["A74"] = TARGET
        recap["A74"].number_format = '"分公司实时出清复盘（"yyyy/m/d")"'
        recap["Q10000"] = "无关数据"
        sheet = book["汕头"]
        sheet["B2"], sheet["D2"] = "实际上网 电量", "日前 出清"
        sheet["B4"], sheet["C4"], sheet["D4"] = "#N/A", " 123.5 ", False
        sheet["A5"] = "01:00"
        self.check(book)
        recap["A74"] = date(2026, 11, 7)
        self.check(book, "检测到实时复盘日期")

    def test_hours_and_blocks_validation_parity(self):
        for coordinate, value, message in (
            ("A5", "0:00", "重复小时"), ("A6", None, "缺少小时"),
            ("A28", "24:00", "额外小时"), ("A1", "9号机", "缺少机组块"),
            ("A31", "1号机", "重复机组块"), ("A1", None, "缺少机组名称"),
        ):
            with self.subTest(coordinate=coordinate, value=value):
                book = unit_workbook()
                book["汕头"][coordinate] = value
                self.check(book, message)


class OptionalUnitBlockTests(unittest.TestCase):
    def parse(self, workbook):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "units.xlsx"
            workbook.save(path)
            return MODULE.parse_realtime_unit_workbook(path, TARGET)

    def test_missing_new_units_do_not_break_the_existing_fleet(self):
        parsed = self.parse(unit_workbook())
        haimen = next(p for p in parsed["plants"] if p["plant"] == "海门")
        self.assertEqual(
            [unit["unit"] for unit in haimen["units"]],
            ["#1机组", "#2机组", "#3机组", "#4机组"],
        )

    def test_new_unit_blocks_are_picked_up_when_present(self):
        parsed = self.parse(unit_workbook(extra_haimen_units=("5号机", "6号机")))
        haimen = next(p for p in parsed["plants"] if p["plant"] == "海门")
        self.assertEqual(
            [unit["unit"] for unit in haimen["units"]],
            ["#1机组", "#2机组", "#3机组", "#4机组", "#5机组", "#6机组"],
        )

    def test_unknown_unit_block_is_still_rejected(self):
        workbook = unit_workbook()
        unit_block(workbook["汕头"], 91, "9号机")
        with self.assertRaisesRegex(ValueError, "未识别机组块"):
            self.parse(workbook)

    def test_iso_date_text_is_accepted_and_unusable_dates_are_reported(self):
        workbook = unit_workbook()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "units.xlsx"
            workbook.save(path)
            parsed = MODULE.parse_realtime_unit_workbook(path, "2026-11-08")
            self.assertEqual(parsed["realtime_date"], "2026-11-08")
            with self.assertRaisesRegex(ValueError, "目标日期不可用"):
                MODULE.parse_realtime_unit_workbook(path, "11月8日")


if __name__ == "__main__":
    unittest.main()
