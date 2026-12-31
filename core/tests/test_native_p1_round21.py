"""Parity and contract tests for Round 21 (P1-3 + P1-4) Rust migrations."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill

TOOLBOX_TEST_TAGS = ()

ROOT = Path(__file__).resolve().parents[2]
for extra in (
    ROOT,
    ROOT / "modules/reports/market_report",
    ROOT / "modules" / "analysis" / "trade_analysis",
    ROOT / "modules" / "upload" / "energy_summary",
):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from shared.native import write as native_write
from shared.native.excel import native_binary
from gd_power_report import company_clearing_xlsx as clearing
from gd_power_report.collector import market as collector_market
import generate_electricity_report as trade_report
import find_output_range_deviation_days as dev_days
import summarize_511_excel as sum511


def _build_comparison_workbook(path: Path, report_date: date) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "分公司"
    ws["A2"] = report_date
    ws.merge_cells("D4:E4")
    ws["D4"] = "日前出清"
    ws["D5"] = "电量"
    ws["E5"] = "电价"
    ws.merge_cells("F4:G4")
    ws["F4"] = "日前偏差"
    ws["F5"] = "电量"
    ws["G5"] = "边际贡献"
    ws.merge_cells("H4:I4")
    ws["H4"] = "中长期"
    ws["H5"] = "电量"
    ws["I5"] = "边际贡献"
    ws.merge_cells("J4:K4")
    ws["J4"] = "当日合计"
    ws["J5"] = "电能电费"
    ws["K5"] = "容量电费"
    ws["A6"] = "分公司"
    ws["D6"] = 1200.5
    ws["E6"] = 345.67
    ws["F6"] = -12.3
    ws["G6"] = 45.6
    ws["H6"] = 1212.8
    ws["I6"] = 88.9
    ws["J6"] = 420.175
    ws["K6"] = 36.015

    ws_new = wb.create_sheet("新")
    ws_new["A6"] = report_date
    ws_new.merge_cells("D4:E4")
    ws_new["D4"] = "日前出清"
    ws_new["D5"] = "电量"
    ws_new["E5"] = "电价"
    ws_new.merge_cells("F4:G4")
    ws_new["F4"] = "日前偏差"
    ws_new["F5"] = "电量"
    ws_new["G5"] = "边际贡献"
    ws_new.merge_cells("H4:I4")
    ws_new["H4"] = "中长期"
    ws_new["H5"] = "电量"
    ws_new["I5"] = "边际贡献"
    ws_new.merge_cells("J4:K4")
    ws_new["J4"] = "当日合计"
    ws_new["J5"] = "电能电费"
    ws_new["K5"] = "容量电费"
    ws_new["A8"] = "分公司火电"
    ws_new["D8"] = 1200.5
    ws_new["E8"] = 345.67
    ws_new["F8"] = -12.3
    ws_new["G8"] = 45.6
    ws_new["H8"] = 1212.8
    ws_new["I8"] = 88.9
    ws_new["J8"] = 420.175
    ws_new["K8"] = 36.015

    ws_brief = wb.create_sheet("快报 (2)")
    ws_brief["A3"] = report_date
    ws_brief["A4"] = "一、日前市场简析：全省日前均价351.20元/MWh。"

    ws_basic = wb.create_sheet("基础信息")
    ws_basic["A2"] = "汕头"
    ws_basic["B3"] = "#1机组"
    ws_basic["C3"] = "运行"
    ws_basic["B4"] = "#2机组"
    ws_basic["C4"] = "备用"

    # Large unit sheet that comparison reader should skip via wildcard selected filter.
    ws_unit = wb.create_sheet("汕头")
    for r in range(1, 50):
        ws_unit.cell(r, 1, f"row-{r}")
    wb.save(path)
    wb.close()


def _build_trading_workbook(path: Path) -> None:
    wb = Workbook()
    ws_sum = wb.active
    ws_sum.title = "日前"
    rows_map = [
        (4, "分公司火电"),
        (5, "汕头"),
        (8, "汕头#1机组"),
        (9, "汕头#2机组"),
        (10, "汕头#3机组"),
        (13, "海门"),
        (16, "海门#1机组"),
        (17, "海门#2机组"),
        (18, "海门#3机组"),
        (19, "海门#4机组"),
        (21, "东莞"),
    ]
    for idx, (r, name) in enumerate(rows_map, start=1):
        ws_sum.cell(r, 1, name)
        ws_sum.cell(r, 3, 60.0)
        ws_sum.cell(r, 4, 290.0)
        ws_sum.cell(r, 5, 0.72)
        ws_sum.cell(r, 6, 100.0 + idx)
        ws_sum.cell(r, 7, 340.0 + idx)
        ws_sum.cell(r, 8, 95.0 + idx)
        ws_sum.cell(r, 9, 5.0)
        ws_sum.cell(r, 10, 12.0)
        ws_sum.cell(r, 11, 2.5)

    ws_offer = wb.create_sheet("运行补偿")
    ws_offer.cell(1, 1, "海门#1机组")
    ws_offer.cell(2, 17, "厂用电率")
    ws_offer.cell(2, 18, 0.05)
    ws_offer.cell(3, 17, "段号")
    ws_offer.cell(4, 18, 200.0)
    ws_offer.cell(4, 19, 400.0)
    ws_offer.cell(4, 20, 300.0)
    ws_offer.cell(5, 18, 400.0)
    ws_offer.cell(5, 19, 600.0)
    ws_offer.cell(5, 20, 350.0)

    for plant in ("汕头", "海门", "东莞"):
        ws = wb.create_sheet(plant)
        ws.cell(1, 1, "1号机")
        for h in range(24):
            r = 4 + h
            ws.cell(r, 1, f"{h}:00")
            ws.cell(r, 2, 300.0)
            ws.cell(r, 3, 310.0)
            ws.cell(r, 5, 320.0 + h)
            ws.cell(r, 6, 330.0 + (h % 5) * 10)
            ws.cell(r, 7, 315.0 + h)
            ws.cell(r, 8, 335.0)
            ws.cell(r, 10, 280.0)
            ws.cell(r, 11, 20.0 + h)
        # Ensure vertical block loop condition `len - 30` passes
        ws.cell(65, 1, "")

    for unit in ("海风", "鮀莲", "归湖"):
        ws = wb.create_sheet(unit)
        for h in range(24):
            r = 4 + h
            ws.cell(r, 1, f"{h}:00")
            ws.cell(r, 2, 50.0 + h)
            ws.cell(r, 3, 280.0)
            ws.cell(r, 4, 48.0 + h)
            ws.cell(r, 5, 275.0)
            ws.cell(r, 12, 45.0)
            ws.cell(r, 13, 290.0)
        ws.cell(28, 31, 312.34)

    wb.save(path)
    wb.close()


def _build_511_workbook(path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "汕头#01机组"
    ws.append(["时刻", "日前出清电量", "结算电价"])
    for h in range(24):
        t_val = time(h, 0) if h < 12 else f"{h}:00"
        ws.append([t_val, 120.25 + h, f"{301.125 + h:.3f}"])
        ws.cell(h + 2, 2).number_format = "0.00"
    ws2 = wb.create_sheet("说明页")
    ws2.append(["备注", "内容"])
    ws2.append(["无数据", "跳过"])
    wb.save(path)
    wb.close()


@unittest.skipUnless(native_binary(), "build native/price-xlsx first")
class Round21NativeMigrationsTests(unittest.TestCase):
    def test_columnar_save_frame_parity_and_readback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frame = pd.DataFrame({
                "日期": pd.to_datetime(["2026-10-01", "2026-10-02", pd.NaT, "2026-10-04"]),
                "时刻": ["00:00", "00:15", None, "23:45"],
                "电价": np.array([312.5, np.nan, -15.25, 0.0], dtype=np.float64),
                "序号": np.array([1, 2, 3, 4], dtype=np.int64),
                "标记": np.array([True, False, True, False], dtype=np.bool_),
                "文本": ["普通<>&\"", "=1+2", "#DIV/0!", ""],
                "混合": pd.Series([10, "abc", timedelta(hours=6), time(12, 30)], dtype=object),
            })
            base_header = {
                "font": Font(bold=True),
                "fill": PatternFill("solid", fgColor="D9E2F3"),
                "border": load_workbook_border(),
                "alignment": Alignment(horizontal="center"),
                "protection": load_workbook_protection(),
                "number_format": "@",
                "quotePrefix": False,
                "pivotButton": False,
            }
            layout = {
                "日期": {
                    "width": 14,
                    "header_style": base_header,
                    "data_style": {**base_header, "font": Font(bold=False), "number_format": "yyyy-mm-dd"},
                },
                "电价": {
                    "width": 12,
                    "header_style": base_header,
                    "data_style": {**base_header, "font": Font(bold=False), "number_format": "0.00"},
                },
            }
            rust_path = root / "rust.xlsx"
            with patch.dict(os.environ, TOOLBOX_XLSX_BACKEND="rust"):
                self.assertTrue(native_write.save_frame(frame, rust_path, "整合数据", layout))

            reopened = load_workbook(rust_path, data_only=False)
            try:
                ws = reopened["整合数据"]
                self.assertEqual(ws.freeze_panes, "A2")
                self.assertEqual([ws.cell(1, c).value for c in range(1, 8)], list(frame.columns))
                self.assertEqual(ws["A2"].value, datetime(2026, 10, 1))
                self.assertEqual(ws["A2"].number_format, "yyyy-mm-dd")
                self.assertIsNone(ws["A4"].value)
                self.assertEqual(ws["B2"].value, "00:00")
                self.assertIsNone(ws["B4"].value)
                self.assertEqual(ws["B5"].value, "23:45")
                self.assertAlmostEqual(ws["C2"].value, 312.5)
                self.assertEqual(ws["C2"].number_format, "0.00")
                self.assertIsNone(ws["C3"].value)
                self.assertEqual(ws["C3"].number_format, "0.00")
                self.assertAlmostEqual(ws["C4"].value, -15.25)
                self.assertEqual(ws["D5"].value, 4)
                self.assertIs(ws["E2"].value, True)
                self.assertIs(ws["E3"].value, False)
                self.assertEqual(ws["F2"].value, '普通<>&"')
                self.assertEqual(ws["F3"].value, "=1+2")
                self.assertEqual(ws["F4"].value, "#DIV/0!")
                self.assertEqual(ws["G2"].value, 10)
                self.assertEqual(ws["G3"].value, "abc")
                self.assertEqual(ws["G4"].value, timedelta(hours=6))
                self.assertEqual(ws["G5"].value, time(12, 30))
            finally:
                reopened.close()

            # Zero-row DataFrame contract
            empty_path = root / "empty.xlsx"
            with patch.dict(os.environ, TOOLBOX_XLSX_BACKEND="rust"):
                self.assertTrue(native_write.save_frame(frame.iloc[0:0], empty_path, "整合数据", layout))
            wb_empty = load_workbook(empty_path)
            try:
                self.assertEqual(wb_empty["整合数据"].max_row, 1)
            finally:
                wb_empty.close()

    def test_comparison_workbook_native_parity_and_collector_auto_skip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "出清情况（分公司2026.10.06）.xlsx"
            _build_comparison_workbook(path, date(2026, 10, 6))
            with patch.dict(os.environ, TOOLBOX_XLSX_BACKEND="python", TOOLBOX_DOMAIN_BACKEND="python"):
                py_date = clearing.infer_day_ahead_comparison_date(path)
                py_parsed = clearing.parse_day_ahead_comparison_workbook(path)
            with patch.dict(os.environ, TOOLBOX_XLSX_BACKEND="rust", TOOLBOX_DOMAIN_BACKEND="rust"):
                rs_date = clearing.infer_day_ahead_comparison_date(path)
                rs_parsed = clearing.parse_day_ahead_comparison_workbook(path)
            self.assertEqual(rs_date, py_date)
            self.assertEqual(rs_parsed, py_parsed)
            # In auto mode, collector micro-helpers must not pay IPC overhead.
            with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="auto"), \
                 patch.object(collector_market, "_native_invoke", side_effect=AssertionError("unexpected IPC")):
                self.assertIsNone(collector_market._native_payload("market_payload", "api_payload", {}))

    def test_direct_path_trading_report_and_deviations_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "出清情况_2026-10-07.xlsx"
            _build_trading_workbook(source)
            py_html = root / "py.html"
            rs_html = root / "rs.html"
            with patch.dict(os.environ, TOOLBOX_XLSX_BACKEND="python", TOOLBOX_DOMAIN_BACKEND="python"):
                trade_report.ReportBuilder(source, py_html).build()
                py_devs = dev_days.workbook_hour_deviations(source, unit_filters=["海门#1机组"])
            with patch.dict(os.environ, TOOLBOX_XLSX_BACKEND="rust", TOOLBOX_DOMAIN_BACKEND="rust"):
                trade_report.ReportBuilder(source, rs_html).build()
                rs_devs = dev_days.workbook_hour_deviations(source, unit_filters=["海门#1机组"])
            self.assertEqual(rs_html.read_text(encoding="utf-8"), py_html.read_text(encoding="utf-8"))
            self.assertEqual(rs_devs, py_devs)
            self.assertTrue(len(rs_devs) > 0)

    def test_direct_path_511_summary_parse_parity_and_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = root / "日前交易结果查询.xlsx"
            _build_511_workbook(good)
            with patch.dict(os.environ, TOOLBOX_XLSX_BACKEND="python", TOOLBOX_DOMAIN_BACKEND="python"):
                py_units = sum511.parse_workbook(good)
            with patch.dict(os.environ, TOOLBOX_XLSX_BACKEND="rust", TOOLBOX_DOMAIN_BACKEND="rust"):
                rs_units = sum511.parse_workbook(good)
            self.assertEqual(rs_units, py_units)
            self.assertEqual(rs_units[0][1][0].number_format, "0.00")
            self.assertEqual(rs_units[0][2][0].number_format, "0.000")

            # Missing slot raises exact ValueError without fallback
            bad = root / "bad.xlsx"
            wb = Workbook()
            ws = wb.active
            ws.title = "汕头#1机组"
            ws.append(["时刻", "电量", "结算电价"])
            ws.append(["00:00", 10.0, 300.0])
            wb.save(bad)
            wb.close()
            with patch.dict(os.environ, TOOLBOX_XLSX_BACKEND="rust", TOOLBOX_DOMAIN_BACKEND="rust"):
                with self.assertRaisesRegex(ValueError, "缺少时段"):
                    sum511.parse_workbook(bad)


def load_workbook_border():
    from openpyxl.styles import Border
    return Border()


def load_workbook_protection():
    from openpyxl.styles import Protection
    return Protection()


if __name__ == "__main__":
    unittest.main()
