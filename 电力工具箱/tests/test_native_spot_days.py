import math
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import openpyxl

from toolbox.runtime import ToolPaths, load_module
from toolbox_native_excel import excel_session

TOOLBOX_TEST_TAGS = ()


class NativeSpotPrices(unittest.TestCase):
    day = date(2028, 2, 29)

    @classmethod
    def setUpClass(cls):
        paths = ToolPaths(Path(__file__).resolve().parents[2])
        cls.spot = load_module("native_spot_price_days_tests", paths.spot_price_update)

    def row(self, points, offset=0):
        return dict(unitId=1, date=(self.day + timedelta(days=offset)).isoformat(), acPrice=points)

    def parse(self, rows, skip=False, dates=None):
        return self.spot.parse_price_payload({"data": rows}, unit_id="1",
            expected_dates=dates or (self.day,), label="合成电价", skip_incomplete=skip)

    def both(self, rows, **options):
        outcomes = []
        for mode in ("python", "rust"):
            messages = []
            with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND=mode), \
                    patch.object(self.spot, "log", messages.append):
                try:
                    outcome = self.parse(rows, **options)
                except (ValueError, RuntimeError) as exc:
                    outcome = type(exc), str(exc)
                outcomes.append((outcome, messages))
        self.assertEqual(*outcomes)
        return outcomes[1]

    def test_invalid_hours_errors_and_duplicate_precedence(self):
        valid = self.row(list(range(24)))
        with excel_session():
            for bad in [True, False, None, "-", "", "bad", "inf", float("nan"),
                        float("-inf"), [], {}, "1e9999", "1__2"]:
                with self.subTest(kind=type(bad).__name__):
                    invalid = self.row([0]*7 + [bad] + [1]*16)
                    error, _ = self.both([invalid, valid, valid])
                    self.assertIs(error[0], ValueError)
                    self.assertIn("07:00", error[1])
                    error, log = self.both([invalid, valid, valid], skip=True)
                    self.assertIs(error[0], RuntimeError)
                    self.assertIn("重复完整", error[1])
                    self.assertEqual(len(log), 1)
                    self.assertIn("07:00", log[0])

    def test_order_count_dates_and_finite_conversion(self):
        values = ["-0.0", "1_000", "１２.５", " -6e-2 "] + list(range(20))
        valid = self.row(values)
        rows = [None, dict(valid, unitId=2), dict(valid, date="2028-02-30"),
                self.row(None), self.row([1]*25), self.row(values, 2),
                dict(valid, date="2028-2-29"), dict(valid, date="bad")]
        dates = tuple(self.day + timedelta(days=i) for i in (3,0,1,2))
        actual, logs = self.both(rows, skip=True, dates=dates)
        self.assertEqual(list(actual), [dates[3], dates[1]])
        self.assertEqual(actual[self.day][:4], (0, 1000, 12.5, -.06))
        self.assertEqual(math.copysign(1, actual[self.day][0]), -1)
        self.assertEqual(len(logs), 3)
        self.assertIn("实际为 0 个", logs[0])
        self.assertIn("实际为 25 个", logs[1])
        self.assertTrue(logs[2].endswith("2028-03-03、2028-03-01"))
        error, _ = self.both(rows)
        self.assertIn("实际为 0 个", error[1])

    def test_both_market_sheets_read_back_all_hours_and_formats(self):
        m = self.spot
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="rust"):
            path = Path(tmp) / "归湖.xlsx"
            book = openpyxl.Workbook()
            names = [m.DAY_AHEAD_SHEET, m.REAL_TIME_SHEET]
            book.active.title = names[0]
            book.create_sheet(names[1])
            for sheet in book:
                sheet.append(["日期"] + [f"{k}时" for k in range(24)])
                sheet.append([self.day])
                sheet["A2"].number_format = "m/d/yy"
                for col in range(2, 26):
                    sheet.cell(2, col).number_format = "0.0000"
            book.save(path)
            book.close()
            values = [[offset + hour / 4 for hour in range(24)] for offset in (-2, 40)]
            target = m.default_targets(path, Path(tmp) / "鮀莲.xlsx")[0]
            series = [self.parse([self.row([str(v) for v in curve])]) for curve in values]
            item = m.prepare_workbook(m.TargetPrices(target, "test", "1", "test", *series), overwrite=True)
            m.commit_prepared_workbooks((item,), create_backup=False)
            book = openpyxl.load_workbook(path)
            try:
                self.assertEqual(book.sheetnames, names)
                for sheet, curve in zip(book, values, strict=True):
                    self.assertEqual(sheet["A2"].value.date(), self.day)
                    self.assertEqual(sheet["A2"].number_format, "m/d/yy")
                    self.assertEqual([c.value for c in sheet[2][1:]], curve)
                    self.assertEqual([c.number_format for c in sheet[2][1:]], ["0.0000"]*24)
                    self.assertIsNone(sheet["Z2"].value)
            finally:
                book.close()
