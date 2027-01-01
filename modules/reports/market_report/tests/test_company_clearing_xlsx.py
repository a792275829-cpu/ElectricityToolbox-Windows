"""Offline coverage for the clearing workbook parser's header contract.

The workbook layout is the fragile part: metrics are located by merged parent
headers plus child labels, so a shifted column silently produces wrong numbers
instead of an error. These tests pin that contract with in-memory workbooks and
never touch real business files, credentials or the network.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import date, datetime, time
from pathlib import Path
from unittest import mock

TOOLBOX_TEST_TAGS = ()
TOOL_DIR = Path(__file__).resolve().parents[1]
ROOT = TOOL_DIR.parents[2]
for entry in (str(ROOT), str(TOOL_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import openpyxl  # noqa: E402

from gd_power_report import company_clearing_xlsx as MODULE  # noqa: E402
from gd_power_report import workbook_reader  # noqa: E402
from gd_power_report.print_tables import split_print_table_blocks  # noqa: E402
from gd_power_report.report import _prepare_appendix_for_display  # noqa: E402


def report_sheet(title: str = MODULE.SHEET_NAME):
    """A sheet whose shape passes the day-report detection check."""

    sheet = openpyxl.Workbook().active
    sheet.title = title
    sheet["A4"] = "日前市场简析：竞价空间回落，价格小幅下行。"
    sheet["A68"] = "实时市场简析：晚高峰价格上行。"
    sheet["Q4"] = "满足 17 列要求"
    return sheet


def recap_sheet(
    *,
    energy: float | None = 1000.0,
    fee: float | None = 400000.0,
    capacity: float | None = 20000.0,
    capacity_standalone: bool = False,
    summary_label: str = "分公司火电",
) -> "openpyxl.worksheet.worksheet.Worksheet":
    """Header rows 2/3 plus a company recap row, matching the real layout."""

    sheet = openpyxl.Workbook().active
    sheet.title = MODULE.SHEET_NAME
    sheet["A4"] = "日前市场简析"
    sheet["B2"] = "日前出清"
    sheet.merge_cells("B2:C2")
    sheet["B3"] = "电量"
    sheet["C3"] = "电价"
    sheet["D2"] = "当日合计"
    sheet.merge_cells("D2:E2")
    sheet["D3"] = "电能电费"
    if capacity_standalone:
        # A lone "容量电费" header without a parent group; the recap row still
        # carries the fee, so the fallback path must supply the capacity part.
        sheet["F3"] = "容量电费"
        sheet["F5"] = capacity
    else:
        sheet["E3"] = "容量电费"
        sheet["E5"] = capacity

    sheet["A5"] = summary_label
    sheet["B5"] = energy
    sheet["C5"] = 300.0
    sheet["D5"] = fee
    return sheet


class NumberHelperTests(unittest.TestCase):
    def test_numbers_accept_numeric_text_and_reject_noise(self):
        self.assertEqual(MODULE._number(3), 3.0)
        self.assertEqual(MODULE._number("2.5"), 2.5)
        for value in (None, True, False, "abc", "", "#N/A", "#DIV/0!"):
            self.assertIsNone(MODULE._number(value), value)

    def test_meaningful_number_drops_zero_and_near_zero(self):
        self.assertIsNone(MODULE._meaningful_number(0))
        self.assertIsNone(MODULE._meaningful_number(1e-12))
        self.assertEqual(MODULE._meaningful_number(-2), -2.0)

    def test_difference_needs_both_sides(self):
        self.assertEqual(MODULE._difference(5, 3), 2)
        self.assertIsNone(MODULE._difference(None, 3))
        self.assertIsNone(MODULE._difference(5, None))


class DateHelperTests(unittest.TestCase):
    def test_as_date_reads_the_three_supported_text_forms(self):
        self.assertEqual(MODULE._as_date(datetime(2026, 10, 11, 8, 0)), date(2026, 10, 11))
        self.assertEqual(MODULE._as_date(date(2026, 10, 11)), date(2026, 10, 11))
        for text in ("2026-10-11", "2026/10/11", "2026.10.11", " 2026-10-11 "):
            self.assertEqual(MODULE._as_date(text), date(2026, 10, 11), text)
        self.assertIsNone(MODULE._as_date("10月11日"))

    def test_date_label_names_the_weekday(self):
        self.assertEqual(MODULE._date_label(date(2026, 10, 11)), "10月11日（周日）")
        self.assertEqual(MODULE._date_label(date(2026, 1, 1)), "1月1日（周四）")


class SheetSelectionTests(unittest.TestCase):
    def test_preferred_sheet_must_exist(self):
        workbook = openpyxl.Workbook()
        workbook.active.title = MODULE.SHEET_NAME
        with self.assertRaisesRegex(ValueError, "缺少工作表：不存在"):
            MODULE._select_report_sheet(workbook, "不存在")

    def test_named_sheet_wins_without_shape_check(self):
        workbook = openpyxl.Workbook()
        workbook.active.title = "无关"
        workbook.create_sheet(MODULE.SHEET_NAME)
        self.assertEqual(
            MODULE._select_report_sheet(workbook).title, MODULE.SHEET_NAME
        )

    def test_alias_sheet_needs_the_report_shape(self):
        workbook = openpyxl.Workbook()
        workbook.active.title = MODULE.ENERGY_METRICS_SHEET_NAME
        workbook.active["A1"] = "只是汇总表"
        with self.assertRaisesRegex(ValueError, "缺少可识别的日报工作表"):
            MODULE._select_report_sheet(workbook)

    def test_alias_sheet_without_day_narrative_names_the_real_defect(self):
        workbook = openpyxl.Workbook()
        workbook.active.title = MODULE.ENERGY_METRICS_SHEET_NAME
        sheet = workbook.active
        sheet["A2"] = datetime(2026, 11, 7)
        sheet["Q4"] = "占位"
        sheet["A71"] = "二、实时市场简析"
        with self.assertRaisesRegex(ValueError, "缺少“日前市场简析"):
            MODULE._select_report_sheet(workbook)

    def test_alias_sheet_accepts_the_short_narrative_heading(self):
        workbook = openpyxl.Workbook()
        workbook.active.title = MODULE.ENERGY_METRICS_SHEET_NAME
        sheet = workbook.active
        sheet["A4"] = "日前简析：\n    1.运行日统调负荷需求上涨。"
        sheet["Q4"] = "占位"
        sheet["A71"] = "二、实时市场简析"
        self.assertEqual(
            MODULE._select_report_sheet(workbook).title,
            MODULE.ENERGY_METRICS_SHEET_NAME,
        )

    def test_fallback_picks_the_highest_versioned_snapshot(self):
        workbook = openpyxl.Workbook()
        workbook.active.title = "说明"
        for name in ("快报 (2)", "快报 (3)", "快报 (10)"):
            sheet = workbook.create_sheet(name)
            sheet["A4"] = "日前市场简析"
            sheet["A70"] = "实时市场简析"
            sheet["Q4"] = "占位"
        self.assertEqual(MODULE._select_report_sheet(workbook).title, "快报 (10)")

    def test_fallback_ignores_sheets_without_the_report_shape(self):
        workbook = openpyxl.Workbook()
        workbook.active.title = "说明"
        sheet = workbook.create_sheet("快报 (1)")
        sheet["A4"] = "别的表"
        with self.assertRaises(ValueError):
            MODULE._select_report_sheet(workbook)


class WorkbookFileTests(unittest.TestCase):
    def test_strategies_prefer_the_main_quick_report_for_the_report_date(self):
        report_date = date(2027, 1, 1)
        sheet = report_sheet()
        sheet["A6"] = report_date
        workbook = sheet.parent
        quick = workbook.create_sheet("快报")
        quick.merge_cells("A42:AG42")
        quick["A42"] = (
            "日前简析：\n 1. 市场简析。\n 2. 汕头厂：汕头策略。\n"
            " 3. 海门厂：海门策略。各机组日前偏差收益分别为：1万元与2万元。\n"
            " 4. 东莞厂：东莞策略。"
        )
        quick["A43"] = "实时简析：实时均价。"
        quick["A44"].number_format = '"分公司火电出清明细（"yyyy/m/d"）"'
        snapshot = workbook.create_sheet("快报(实时) (2)")
        snapshot["A42"] = "日前简析：\n 2. 汕头厂：快照策略。"
        snapshot["A43"] = report_date

        with tempfile.TemporaryDirectory() as folder:
            for day, expected in (
                (report_date, [
                    {"plant": "汕头厂", "text": "汕头策略。"},
                    {"plant": "海门厂", "text": "海门策略。各机组日前偏差收益分别为：1万元与2万元。"},
                    {"plant": "东莞厂", "text": "东莞策略。"},
                ]),
                (date(2026, 12, 31), [{"plant": "汕头厂", "text": "快照策略。"}]),
            ):
                with self.subTest(quick_report_date=day):
                    quick["A44"] = day
                    source = Path(folder) / f"出清情况-{day.isoformat()}.xlsx"
                    workbook.save(source)
                    report = MODULE.parse_daily_report_workbook(source)
                    self.assertEqual(report["report_date"], report_date.isoformat())
                    self.assertEqual(report["strategies"], expected)
        workbook.close()

    def test_report_date_comes_from_a6_then_a2_then_filename(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            workbook = openpyxl.Workbook()
            sheet = workbook.active
            sheet.title = MODULE.SHEET_NAME
            sheet["A4"] = "日前市场简析"
            sheet["Q4"] = "占位"
            sheet["A6"] = datetime(2026, 10, 11)
            path = base / "出清情况.xlsx"
            workbook.save(path)
            self.assertEqual(MODULE.infer_report_date(path), date(2026, 10, 11))

            sheet["A6"] = None
            sheet["A2"] = "2026/10/12"
            workbook.save(path)
            self.assertEqual(MODULE.infer_report_date(path), date(2026, 10, 12))

            sheet["A2"] = None
            workbook.save(path)
            renamed = base / "分公司2026.10.13出清情况.xlsx"
            path.rename(renamed)
            self.assertEqual(MODULE.infer_report_date(renamed), date(2026, 10, 13))

    def test_unreadable_date_lists_no_guess(self):
        with tempfile.TemporaryDirectory() as folder:
            workbook = openpyxl.Workbook()
            sheet = workbook.active
            sheet.title = MODULE.SHEET_NAME
            sheet["A4"] = "日前市场简析"
            sheet["Q4"] = "占位"
            path = Path(folder) / "出清情况.xlsx"
            workbook.save(path)
            with self.assertRaisesRegex(ValueError, "无法从“新快报”工作表识别报告日期"):
                MODULE.infer_report_date(path)

    def test_only_xlsx_files_are_accepted(self):
        with tempfile.TemporaryDirectory() as folder:
            wrong = Path(folder) / "出清情况.xls"
            wrong.write_bytes(b"x")
            with self.assertRaisesRegex(ValueError, "不存在或格式不正确"):
                MODULE.validate_report_workbook(wrong)
            with self.assertRaisesRegex(ValueError, "不存在或格式不正确"):
                MODULE.validate_report_workbook(Path(folder) / "无.xlsx")


class ReportDateReaderTests(unittest.TestCase):
    """The D-day full-day clearing tables must not make date inference slow."""

    def make_workbook(self, folder: Path, *, full_day_rows: int = 0) -> Path:
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = MODULE.SHEET_NAME
        sheet["A4"] = "日前市场简析"
        sheet["A6"] = datetime(2026, 11, 9)
        sheet["A70"] = "实时市场简析"
        sheet["Q4"] = "占位"
        # The added full-day clearing detail lives inside the report sheet and
        # carries formulas/styles; expanding all of it used to cost seconds.
        for row in range(200, 200 + full_day_rows):
            for column in range(1, 21):
                sheet.cell(row, column).value = f"={row}.{column}" if column > 1 else f"{row}:00"
        path = folder / "出清情况（分公司2026.11.9）.xlsx"
        workbook.save(path)
        workbook.close()
        return path

    def track_loads(self):
        calls: list[bool | None] = []
        original = workbook_reader.load_workbook

        def tracked(path, **kwargs):
            calls.append(kwargs.get("read_only"))
            return original(path, **kwargs)

        return calls, mock.patch.object(MODULE, "load_workbook", side_effect=tracked)

    def test_standalone_date_read_never_expands_the_workbook(self):
        with tempfile.TemporaryDirectory() as folder:
            path = self.make_workbook(Path(folder), full_day_rows=1200)
            calls, patcher = self.track_loads()
            with patcher:
                self.assertEqual(MODULE.infer_report_date(path), date(2026, 11, 9))
            self.assertEqual(calls, [True])

    def test_all_date_cells_keep_their_order_on_the_read_only_path(self):
        for coordinate in ("A6", "A2", "A7"):
            with self.subTest(coordinate=coordinate), tempfile.TemporaryDirectory() as folder:
                workbook = openpyxl.Workbook()
                workbook.active.title = MODULE.SHEET_NAME
                workbook.active[coordinate] = "2026/11/9"
                path = Path(folder) / "出清情况.xlsx"
                workbook.save(path)
                workbook.close()
                self.assertEqual(MODULE.infer_report_date(path), date(2026, 11, 9))

    def test_caller_workbook_is_reused_instead_of_loaded_again(self):
        with tempfile.TemporaryDirectory() as folder:
            path = self.make_workbook(Path(folder))
            loads: list[bool | None] = []
            original = workbook_reader._load_workbook

            def counted(inner_path, **kwargs):
                loads.append(kwargs.get("read_only"))
                return original(inner_path, **kwargs)

            @workbook_reader.reuse_workbook_inputs
            def scenario():
                workbook_reader.load_workbook(path, data_only=True, read_only=False)
                return MODULE.infer_report_date(path)

            with mock.patch.object(workbook_reader, "_load_workbook", side_effect=counted):
                detected = scenario()
            self.assertEqual(detected, date(2026, 11, 9))
            self.assertEqual(loads, [False])

    def test_legacy_sheet_names_keep_the_full_parser(self):
        with tempfile.TemporaryDirectory() as folder:
            workbook = openpyxl.Workbook()
            sheet = workbook.active
            sheet.title = "快报 (1)"
            sheet["A4"] = "日前市场简析"
            sheet["A6"] = datetime(2026, 11, 9)
            sheet["A70"] = "实时市场简析"
            sheet["Q4"] = "占位"
            path = Path(folder) / "出清情况.xlsx"
            workbook.save(path)
            workbook.close()
            calls, patcher = self.track_loads()
            with patcher:
                self.assertEqual(MODULE.infer_report_date(path), date(2026, 11, 9))
            self.assertEqual(calls, [True, False])

    def test_current_template_alias_sheet_skips_the_full_parse(self):
        """Current workbooks carry 新 (not 新快报); the fast path must follow.

        加了 D 日全天出清明细后，日报表仍叫“新”。此前只读通道只认“新快报”，
        导致每次识别日期都退化成整本工作簿的完整解析（数秒）。
        """
        with tempfile.TemporaryDirectory() as folder:
            workbook = openpyxl.Workbook()
            workbook.active.title = "基础信息"
            workbook.active["A1"] = "基础信息"
            for name in ("快报", "快报  (日前)"):
                workbook.create_sheet(name)["A4"] = "占位"
            report = workbook.create_sheet(MODULE.ENERGY_METRICS_SHEET_NAME)
            report["A4"] = "日前市场简析"
            report["A6"] = datetime(2026, 11, 10)
            report["A70"] = "实时市场简析"
            report["Q4"] = "占位"
            for row in range(200, 1400):
                for column in range(1, 21):
                    report.cell(row, column).value = f"={row}.{column}" if column > 1 else f"{row}:00"
            path = Path(folder) / "出清情况（分公司2026.11.10）.xlsx"
            workbook.save(path)
            workbook.close()
            calls, patcher = self.track_loads()
            with patcher:
                self.assertEqual(MODULE.infer_report_date(path), date(2026, 11, 10))
            self.assertEqual(calls, [True])

    def test_alias_sheet_without_narrative_keeps_the_full_parser(self):
        # A4 为空时完整解析改按收益模板识别，只读通道不猜，仍然交回完整解析。
        with tempfile.TemporaryDirectory() as folder:
            workbook = openpyxl.Workbook()
            sheet = workbook.active
            sheet.title = MODULE.ENERGY_METRICS_SHEET_NAME
            sheet["A6"] = date(2026, 11, 8)
            sheet["B2"] = "日前出清"
            sheet.merge_cells("B2:C2")
            sheet["B3"] = "电量"
            sheet["C3"] = "电价"
            sheet["A5"] = "分公司火电"
            sheet["Q4"] = "占位"
            path = Path(folder) / "出清情况.xlsx"
            workbook.save(path)
            workbook.close()
            calls, patcher = self.track_loads()
            with patcher:
                self.assertEqual(MODULE.infer_report_date(path), date(2026, 11, 8))
            self.assertEqual(calls, [True, False])

    def test_unsupported_read_only_channel_falls_back_to_full_parser(self):
        with tempfile.TemporaryDirectory() as folder:
            path = self.make_workbook(Path(folder))
            original = workbook_reader.load_workbook

            def flaky(inner_path, **kwargs):
                if kwargs.get("read_only"):
                    raise RuntimeError("read-only channel unsupported")
                return original(inner_path, **kwargs)

            with mock.patch.object(MODULE, "load_workbook", side_effect=flaky):
                self.assertEqual(MODULE.infer_report_date(path), date(2026, 11, 9))

    def test_toolbox_date_entry_point_shares_the_fast_reader(self):
        from gd_power_report import report_dates

        with tempfile.TemporaryDirectory() as folder:
            path = self.make_workbook(Path(folder), full_day_rows=300)
            self.assertEqual(report_dates.infer_report_date(path), date(2026, 11, 9))


class SummaryRowTests(unittest.TestCase):
    def test_company_labels_are_recognised(self):
        for label in ("分公司火电", "分公司", "火电机组合计"):
            sheet = openpyxl.Workbook().active
            sheet["A7"] = label
            self.assertEqual(MODULE._find_company_summary_row(sheet), 7, label)

    def test_new_energy_row_stops_the_scan(self):
        sheet = openpyxl.Workbook().active
        sheet["A3"] = "新能源"
        sheet["A9"] = "分公司"
        self.assertIsNone(MODULE._find_company_summary_row(sheet))

    def test_missing_company_row_returns_none(self):
        sheet = openpyxl.Workbook().active
        sheet["A3"] = "统调"
        self.assertIsNone(MODULE._find_company_summary_row(sheet))


class HeaderHierarchyTests(unittest.TestCase):
    def build(self):
        sheet = openpyxl.Workbook().active
        sheet["B2"] = "日前出清"
        sheet.merge_cells("B2:C2")
        sheet["B3"] = "电量"
        sheet["C3"] = "电价"
        sheet["D2"] = "日前出清合计"
        sheet["D3"] = "电量"
        return sheet

    def test_merged_parent_locates_the_child_column(self):
        sheet = self.build()
        self.assertEqual(
            MODULE._find_header_column_by_hierarchy(
                sheet, "日前出清", ("电量",), before_row=5
            ),
            2,
        )
        self.assertEqual(
            MODULE._find_header_column_by_hierarchy(
                sheet, "日前出清", ("电价",), before_row=5
            ),
            3,
        )

    def test_exact_parent_skips_similar_group_names(self):
        sheet = self.build()
        self.assertEqual(
            MODULE._find_header_column_by_hierarchy(
                sheet, "日前出清", ("电量",), before_row=5, exact_parent=True
            ),
            2,
        )
        self.assertEqual(
            MODULE._find_header_column_by_hierarchy(
                sheet, "日前出清合计", ("电量",), before_row=5, exact_parent=True
            ),
            4,
        )

    def test_unknown_labels_return_none(self):
        sheet = self.build()
        self.assertIsNone(
            MODULE._find_header_column_by_hierarchy(
                sheet, "不存在", ("电量",), before_row=5
            )
        )
        self.assertIsNone(
            MODULE._find_header_column_by_hierarchy(
                sheet, "日前出清", ("电量",), before_row=2
            )
        )


class DayAheadMetricsTests(unittest.TestCase):
    def test_native_recap_columns_match_reopened_merged_headers(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "test.xlsx"
            sheet = recap_sheet(capacity_standalone=True)
            sheet["G1"] = "中 长 期"
            sheet.merge_cells("G1:H1")
            sheet["G4"] = "电量"
            sheet["H4"] = "边际收益"
            sheet["G5"], sheet["H5"] = 2.5, -3.25
            sheet["H5"].number_format = "0.00"
            sheet["I2"] = "旧当日合计"
            sheet["I3"] = "容量电费"
            sheet["I5"] = 100
            sheet["D3"] = "电能量电费"
            sheet.parent.save(path)
            before = path.read_bytes()
            outputs = []
            for mode in ("python", "rust"):
                book = openpyxl.load_workbook(path, data_only=True)
                try:
                    with mock.patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND=mode):
                        outputs.append(MODULE._day_ahead_summary_metrics(book.active))
                    self.assertEqual(book.active["H5"].number_format, "0.00")
                finally:
                    book.close()
            self.assertEqual(outputs[0], outputs[1])
            self.assertEqual(outputs[1]["long_term_margin"], -3.25)
            self.assertEqual(outputs[1]["long_term_energy"], 2.5)
            self.assertEqual(outputs[1]["capacity_fee"], 20000)
            self.assertEqual(outputs[1]["electricity_fee"], 400000)
            self.assertEqual(path.read_bytes(), before)

    def test_price_is_derived_from_fee_and_clearing_energy(self):
        metrics = MODULE._day_ahead_summary_metrics(recap_sheet())
        self.assertEqual(metrics["energy"], 1000.0)
        self.assertEqual(metrics["price"], 300.0)
        self.assertEqual(metrics["electricity_fee"], 400000.0)
        self.assertEqual(metrics["capacity_fee"], 20000.0)
        self.assertEqual(metrics["long_term_energy_price"], 400000.0 / 1000.0 * 1000)
        self.assertEqual(
            metrics["capacity_energy_price"], (400000.0 + 20000.0) / 1000.0 * 1000
        )

    def test_zero_clearing_energy_never_divides(self):
        metrics = MODULE._day_ahead_summary_metrics(recap_sheet(energy=0))
        self.assertIsNone(metrics["long_term_energy_price"])
        self.assertIsNone(metrics["capacity_energy_price"])

    def test_missing_fee_leaves_prices_empty(self):
        metrics = MODULE._day_ahead_summary_metrics(recap_sheet(fee=None))
        self.assertIsNone(metrics["long_term_energy_price"])
        self.assertIsNone(metrics["capacity_energy_price"])

    def test_standalone_capacity_column_is_used_as_fallback(self):
        metrics = MODULE._day_ahead_summary_metrics(
            recap_sheet(capacity_standalone=True)
        )
        self.assertEqual(metrics["capacity_fee"], 20000.0)
        self.assertEqual(
            metrics["capacity_energy_price"], (400000.0 + 20000.0) / 1000.0 * 1000
        )

    def test_missing_company_row_returns_the_full_empty_shape(self):
        sheet = openpyxl.Workbook().active
        sheet["A2"] = "统调"
        metrics = MODULE._day_ahead_summary_metrics(sheet)
        self.assertEqual(
            set(metrics),
            {
                "energy", "price", "long_term_energy_price", "capacity_energy_price",
                "electricity_fee", "capacity_fee", "deviation", "margin",
                "long_term_energy", "long_term_margin", "day_total_energy_price",
                "day_total_capacity_price",
            },
        )
        self.assertTrue(all(value is None for value in metrics.values()))


class EnergyComparisonTests(unittest.TestCase):
    def build_realtime(
        self,
        price_one: float | None,
        price_two: float | None,
        *,
        energy_one: float = 100.0,
        energy_two: float = 300.0,
    ):
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = MODULE.ENERGY_METRICS_SHEET_NAME
        sheet["A68"] = date(2026, 10, 11)
        sheet["F70"] = "实时"
        sheet.merge_cells("F70:G70")
        sheet["F71"] = "电量"
        sheet["G71"] = "电价"
        sheet["P70"] = "电能均价"
        sheet["A72"] = "分公司火电"
        sheet["A81"] = "分公司新能源"
        sheet["F72"], sheet["P72"] = energy_one, price_one
        sheet["F81"], sheet["P81"] = energy_two, price_two
        return workbook

    def test_realtime_price_is_energy_weighted(self):
        metrics = MODULE._energy_comparison_metrics(self.build_realtime(200.0, 400.0))
        self.assertEqual(metrics["realtime_price"], 350.0)
        self.assertEqual(metrics["realtime_fee"], (100 * 200 + 300 * 400) / 1000)
        self.assertIsNone(metrics["day_ahead_price"])

    def test_missing_leg_price_drops_the_realtime_average(self):
        metrics = MODULE._energy_comparison_metrics(self.build_realtime(None, 400.0))
        self.assertIsNone(metrics["realtime_price"])
        self.assertIsNone(metrics["realtime_fee"])

    def test_zero_price_leg_still_counts_its_energy(self):
        # A 0 元/兆瓦时 leg contributes no fee but is real volume, so it lowers
        # the weighted average instead of being dropped.
        metrics = MODULE._energy_comparison_metrics(self.build_realtime(0.0, 400.0))
        self.assertEqual(metrics["realtime_price"], 300.0)

    def test_zero_energy_leg_is_skipped(self):
        metrics = MODULE._energy_comparison_metrics(
            self.build_realtime(None, 400.0, energy_one=0.0)
        )
        self.assertEqual(metrics["realtime_price"], 400.0)


class SeriesTests(unittest.TestCase):
    def build(self, hours: int) -> "openpyxl.worksheet.worksheet.Worksheet":
        sheet = openpyxl.Workbook().active
        for index in range(hours):
            sheet.cell(2 + index, 1).value = f"{index}:00"
            sheet.cell(2 + index, 2).value = 10.0 + index
            sheet.cell(2 + index, 3).value = 300.0 + index
        return sheet

    def test_every_hour_maps_to_its_row(self):
        series = MODULE._series(self.build(24), 2, 3)
        self.assertTrue(series["ready"])
        self.assertEqual(series["labels"][0], "0:00")
        self.assertEqual(series["labels"][23], "23:00")
        self.assertEqual(series["energy"][5], 15.0)
        self.assertEqual(series["price"][23], 323.0)

    def test_missing_hour_stays_empty(self):
        series = MODULE._series(self.build(10), 2, 3)
        self.assertEqual(series["energy"][9], 19.0)
        self.assertIsNone(series["energy"][10])
        self.assertIsNone(series["price"][23])

    def test_all_zero_energy_clears_the_series(self):
        sheet = self.build(24)
        for index in range(24):
            sheet.cell(2 + index, 2).value = 0
        series = MODULE._series(sheet, 2, 3)
        self.assertFalse(series["ready"])
        self.assertTrue(all(value is None for value in series["energy"]))
        self.assertTrue(all(value is None for value in series["price"]))


HAIMEN_UNITS = ("#1机组", "#2机组", "#3机组", "#4机组", "#5机组", "#6机组")


def haimen_recap_sheet(
    profits: dict[str, object],
    *,
    report_date: date = date(2026, 11, 8),
) -> "openpyxl.worksheet.worksheet.Worksheet":
    """Day-ahead recap with the 海门 6-unit block introduced by the layout update."""

    sheet = openpyxl.Workbook().active
    sheet.title = MODULE.SHEET_NAME
    sheet["A4"] = "日前市场简析：竞价空间回落，价格小幅下行。"
    sheet["A6"] = datetime(report_date.year, report_date.month, report_date.day)
    sheet["A6"].number_format = '"分公司日前出清复盘（"yyyy/m/d")"'
    sheet["A7"] = "单位：万千瓦,万千瓦时,元/MWh,万元"
    sheet["A8"] = "南方分公司"
    sheet["D8"], sheet["G8"], sheet["I8"], sheet["M8"] = "中长期", "日前出清", "日前偏差", "当日合计"
    for cell_range in ("D8:F8", "G8:H8", "I8:K8", "M8:Q8"):
        sheet.merge_cells(cell_range)
    for column, label in (
        ("D", "电量"), ("E", "电价"), ("F", "边际贡献"),
        ("G", "电量"), ("H", "电价"),
        ("I", "电量"), ("J", "电价"), ("K", "边际贡献"),
        ("M", "电能电价"),
    ):
        sheet[f"{column}9"] = label
    sheet["A10"], sheet["B10"] = "火电机组合计", "/"
    sheet["A11"], sheet["B11"] = "海门", "合计"
    last_unit_row = 11 + len(HAIMEN_UNITS)
    sheet.merge_cells(f"A11:A{last_unit_row}")
    for index, unit in enumerate(HAIMEN_UNITS, start=12):
        sheet.cell(index, 2, unit)
        sheet.cell(index, 11, profits.get(unit))
    hour_row = last_unit_row + 3
    for offset in range(24):
        sheet.cell(hour_row + offset, 1, f"{offset}:00")
        sheet.cell(hour_row + offset, 2, 100.0)
    return sheet


class RenewableAppendixTests(unittest.TestCase):
    def test_merged_day_ahead_headers_stay_on_one_line(self):
        from gd_power_report.report import _classify_appendix_rows

        labels = ("日前偏差", "日前全电量")
        rows = [{"cells": [{"value": label, "colspan": 3} for label in labels]}]
        for preserve_source_labels in (False, True):
            with self.subTest(preserve_source_labels=preserve_source_labels):
                prepared = _classify_appendix_rows(rows, preserve_source_labels=preserve_source_labels)
                self.assertEqual([cell["wrap_parts"] for cell in prepared[0]["cells"]],
                                 [[label] for label in labels])

    def test_huadu_uses_new_sheet_values_and_guihu_format(self):
        from gd_power_report.report import _prepare_appendix_for_display

        for separate, hidden in ((False, False), (False, True), (True, False)):
            with self.subTest(separate=separate, hidden=hidden):
                book = openpyxl.Workbook()
                sheet = book.active
                sheet.title = "新快报" if separate else "新"
                source = book.create_sheet("新") if separate else sheet
                sheet["A2"] = "2026-12-01"
                source["A7"] = "2026-12-01"
                sheet.merge_cells("A34:B34")
                sheet["A34"] = "归湖光伏"
                sheet["K34"].number_format = "0%"
                sheet["K34"].font = openpyxl.styles.Font(bold=True)
                row = 43 if separate else 35
                source.cell(row - 1, 1, "归湖光伏")
                source.cell(row, 1, "花都光伏")
                source.cell(row, 3, 0)
                source.cell(row, 11, 0.23)
                source.cell(row, 17, -7)
                sheet["C34"] = -1
                sheet["C34"].number_format = "0;[Red]-0"
                sheet["Q34"] = 1
                sheet["Q34"].number_format = "0;[Red]-0"
                source.row_dimensions[row].hidden = hidden
                table = MODULE._day_appendix_model(sheet, "A32:Q35", [])
                block = _prepare_appendix_for_display(
                    table, "day_ahead", source_faithful_day_recap=True
                )["blocks"][0]
                rows = block["rows"]
                self.assertEqual(sum(r["cells"][0]["value"] == "花都光伏" for r in rows), 1)
                cells = rows[3]["cells"]
                self.assertEqual(cells[0]["wrap_parts"], ["花都光伏"])
                self.assertEqual(cells[0]["colspan"], 2)
                self.assertEqual([cells[i]["value"] for i in (1, 9, 15)], ["0", "23%", "-7"])
                self.assertEqual(cells[9]["style"], rows[2]["cells"][9]["style"])
                self.assertNotIn("color:#FF0000", cells[1]["style"])
                self.assertIn("color:#FF0000", cells[15]["style"])

    def test_huadu_is_not_borrowed_without_a_matching_source_date(self):
        book = openpyxl.Workbook()
        sheet = book.active
        sheet.title = "新快报"
        sheet["A6"] = "2026-12-01"
        sheet["A34"] = "归湖光伏"
        source = book.create_sheet("新")
        source["A34"] = "归湖光伏"
        source["A35"] = "花都光伏"
        for source_date in (None, "2026-11-30"):
            with self.subTest(source_date=source_date):
                source["A6"] = source_date
                table = MODULE._day_appendix_model(sheet, "A34:Q35", [])
                self.assertEqual([r["cells"][0]["value"] for r in table["rows"]], ["归湖光伏", ""])

    def test_old_template_keeps_notes_after_guihu(self):
        sheet = openpyxl.Workbook().active
        sheet.title = "新"
        sheet["A34"] = "归湖光伏"
        sheet["A35"] = "备注：说明"
        table = MODULE._day_appendix_model(sheet, "A34:Q35", [])
        self.assertEqual([r["cells"][0]["value"] for r in table["rows"]], ["归湖光伏", "备注：说明"])


class HaimenSixUnitTests(unittest.TestCase):
    """海门 5、6 号机加入后，出清情况表与策略盈亏都不再按 4 台机组写死。"""

    def test_added_units_stay_inside_the_day_appendix(self):
        sheet = haimen_recap_sheet({unit: 1.0 for unit in HAIMEN_UNITS})
        day_range, _ = MODULE._appendix_ranges(sheet)
        table = MODULE._table_model(sheet, day_range, [])
        labels = [
            str(cell.get("value") or "")
            for row in table["rows"]
            for cell in row["cells"]
        ]
        for unit in HAIMEN_UNITS:
            self.assertIn(unit, labels)

    def test_strategy_profits_cover_the_two_new_units(self):
        profits = dict(zip(HAIMEN_UNITS, (-326, 441, -253, 475, 12, -7)))
        sheet = haimen_recap_sheet(profits)
        strategies = [{
            "plant": "海门厂",
            "text": "海门厂：延续低价欠发增收策略。各机组日前偏差收益分别为："
                    "1万元、2万元、3万元、4万元、5万元与6万元。",
        }]
        synced = MODULE._sync_strategy_profits(strategies, sheet, date(2026, 11, 8))
        self.assertIn(
            "各机组日前偏差收益分别为：-326万元、441万元、-253万元、475万元、12万元与-7万元。",
            synced[0]["text"],
        )

    def test_four_amount_sentence_still_syncs_when_new_units_have_no_clearing(self):
        # 5、6 号机调试、无日前出清时表内为「/」：句中四条金额仍按 #1-#4 对齐。
        profits = {"#1机组": -326, "#2机组": 441, "#3机组": -253, "#4机组": 475,
                   "#5机组": "/", "#6机组": "/"}
        sheet = haimen_recap_sheet(profits)
        strategies = [{
            "plant": "海门厂",
            "text": "各机组日前偏差收益分别为：1万元、2万元、3万元与4万元。",
        }]
        synced = MODULE._sync_strategy_profits(strategies, sheet, date(2026, 11, 8))
        self.assertIn("-326万元、441万元、-253万元与475万元", synced[0]["text"])

    def test_four_amount_sentence_is_kept_when_new_units_report_profits(self):
        profits = dict(zip(HAIMEN_UNITS, (-326, 441, -253, 475, 12, -7)))
        sheet = haimen_recap_sheet(profits)
        text = "各机组日前偏差收益分别为：1万元、2万元、3万元与4万元。"
        synced = MODULE._sync_strategy_profits([{"plant": "海门厂", "text": text}], sheet, date(2026, 11, 8))
        self.assertEqual(synced[0]["text"], text)

    def test_error_values_keep_the_source_sentence(self):
        profits = {unit: "#DIV/0!" for unit in HAIMEN_UNITS}
        sheet = haimen_recap_sheet(profits)
        text = "各机组日前偏差收益分别为：1万元、2万元、3万元、4万元、5万元与6万元。"
        synced = MODULE._sync_strategy_profits([{"plant": "海门厂", "text": text}], sheet, date(2026, 11, 8))
        self.assertEqual(synced[0]["text"], text)


class AppendixRangeTests(unittest.TestCase):
    """取表区域跟随内容下移；60 行只是下限，不能截断表格尾部。"""

    def test_range_tracks_content_past_the_60_row_floor(self):
        sheet = openpyxl.Workbook().active
        sheet.title = MODULE.SHEET_NAME
        sheet["A4"] = "日前市场简析"
        sheet["A6"] = datetime(2026, 11, 8)
        sheet["A6"].number_format = '"分公司日前出清复盘（"yyyy/m/d")"'
        for row in range(7, 44):
            sheet.cell(row, 1, f"明细行{row}")
        sheet["A44"] = "时刻"
        for offset in range(24):
            # 整点是真实时间值而不是文本，等价的 "08:00:00" 也必须被识别。
            sheet.cell(45 + offset, 1, time(offset))
            sheet.cell(45 + offset, 2, 100.0)
        sheet["A69"] = "合计"

        day_range, _ = MODULE._appendix_ranges(sheet)

        self.assertEqual(day_range, "A6:Q69")

    def test_text_hours_keep_their_existing_range(self):
        sheet = openpyxl.Workbook().active
        sheet.title = MODULE.SHEET_NAME
        sheet["A6"] = datetime(2026, 11, 8)
        sheet["A6"].number_format = '"分公司日前出清复盘（"yyyy/m/d")"'
        for offset in range(24):
            sheet.cell(7 + offset, 1, f"{offset}:00")
        sheet["A31"] = "合计"
        day_range, _ = MODULE._appendix_ranges(sheet)
        self.assertEqual(day_range, "A6:Q66")


class NewTemplateTests(unittest.TestCase):
    def test_wide_recap_preserves_notes_hours_and_visible_merge_geometry(self):
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "新"
        workbook.create_sheet("新快报")
        cells = {
            "A2": date(2027, 1, 10), "A4": date(2027, 1, 10),
            "A6": "南方分公司", "K6": "日前出清", "Q6": "当日合计", "U7": "盈亏",
            "A8": "火电机组合计", "U8": 20,
            "A30": "新能源", "M30": "日前全电量", "U31": "盈亏",
            "A32": "分公司", "U32": 5, "B37": "1、测试备注。",
            "A43": "时刻", "B43": "分公司火电", "A71": "合计",
            "A73": date(2027, 1, 10), "A77": "分公司火电", "A85": "分公司新能源",
        }
        for coordinate, value in cells.items():
            sheet[coordinate] = value
        for hour in range(24):
            sheet.cell(47 + hour, 1, f"{hour}:00")
        sheet.merge_cells("A43:A46")
        sheet.row_dimensions[45].hidden = True
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "※改新版-出清情况（分公司2026.12.23).xlsx"
            workbook.save(source)
            self.assertEqual(MODULE.infer_report_date(source), date(2027, 1, 10))
            result = MODULE.parse_daily_report_workbook(source)
        day = result["appendices"]["day_ahead"]
        self.assertEqual((result["source_sheet"], result["realtime_date"]), ("新", "2027-01-10"))
        self.assertIn("2026-12-23", result["warnings"][0])
        self.assertEqual((day["range"], result["appendices"]["realtime"]["range"]), ("A4:U71", "A73:U89"))
        self.assertEqual((len(day["rows"]), len(day["column_widths"])), (67, 21))
        self.assertEqual(day["rows"][33]["cells"][1]["value"], "1、测试备注。")
        block = _prepare_appendix_for_display(day, "day_ahead")["blocks"][0]
        self.assertEqual(block["rows"][33]["cells"][1]["colspan"], 20)
        sections = split_print_table_blocks([block])
        notes = next(section for section in sections if section["rows"][0].get("source_note"))
        self.assertEqual(notes["header_rows"], 0)
        self.assertEqual(notes["rows"], block["rows"][33:38])
        self.assertEqual([row for section in sections for row in section["rows"]], block["rows"])
        self.assertEqual(day["rows"][39]["cells"][0]["rowspan"], 3)
        self.assertEqual([row["cells"][0]["value"] for row in day["rows"][-25:-1]], [f"{h}:00" for h in range(24)])
        self.assertEqual(MODULE._day_ahead_company_profit(sheet), 25)

    def test_source_faithful_tables_preserve_excel_alignment_and_padding(self):
        Alignment = openpyxl.styles.Alignment
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "新"
        cells = {
            "A2": date(2027, 1, 10), "A4": date(2027, 1, 10),
            "A5": "单位：万千瓦,万千瓦时,元/MWh,万元",
            "A6": "南方分公司", "K6": "日前出清", "Q6": "当日合计", "U7": "盈亏",
            "A8": "火电机组合计", "B8": "常规未设对齐", "C8": "顶部靠左", "D8": "底部缩进右对齐",
            "E8": "跨列居中", "F8": "分散对齐", "U8": 20,
            "A30": "新能源", "M30": "日前全电量", "U31": "盈亏",
            "A32": "分公司", "U32": 5, "B37": "1、测试备注。",
            "A43": "时刻", "B43": "分公司火电", "A71": "合计",
        }
        for coordinate, value in cells.items():
            sheet[coordinate] = value
        sheet.merge_cells("A4:U4")
        sheet.merge_cells("A5:U5")
        sheet["A4"].alignment = Alignment(horizontal="left", vertical="center")
        sheet["A5"].alignment = Alignment(horizontal="right", vertical="center")
        sheet["B8"].alignment = Alignment(horizontal="general")
        sheet["C8"].alignment = Alignment(horizontal="left", vertical="top")
        sheet["D8"].alignment = Alignment(horizontal="right", vertical="bottom", indent=2)
        sheet["E8"].alignment = Alignment(horizontal="centerContinuous", vertical="center")
        sheet["F8"].alignment = Alignment(horizontal="distributed", vertical="center")
        sheet["B37"].alignment = Alignment(horizontal="left", vertical="center")

        day = MODULE._day_appendix_model(sheet, "A4:U71", [])
        block = _prepare_appendix_for_display(day, "day_ahead")["blocks"][0]

        title_style = block["rows"][0]["cells"][0]["style"]
        unit_style = block["rows"][1]["cells"][0]["style"]
        row8_cells = block["rows"][4]["cells"]
        note_style = block["rows"][33]["cells"][1]["style"]

        self.assertIn("text-align:left!important", title_style)
        self.assertIn("padding-left:4px", title_style)
        self.assertIn("text-align:right!important", unit_style)
        self.assertIn("padding-right:4px", unit_style)
        self.assertNotIn("text-align:", row8_cells[1]["style"])
        self.assertIn("text-align:left!important", row8_cells[2]["style"])
        self.assertIn("vertical-align:top!important", row8_cells[2]["style"])
        self.assertIn("padding-left:4px", row8_cells[2]["style"])
        self.assertIn("text-align:right!important", row8_cells[3]["style"])
        self.assertIn("vertical-align:bottom!important", row8_cells[3]["style"])
        self.assertIn("padding-right:21px", row8_cells[3]["style"])
        self.assertNotIn("padding-right:4px", row8_cells[3]["style"])
        self.assertIn("text-align:center!important", row8_cells[4]["style"])
        self.assertIn("text-align:justify!important", row8_cells[5]["style"])
        self.assertIn("padding-left:4px", row8_cells[5]["style"])
        self.assertIn("padding-right:4px", row8_cells[5]["style"])
        self.assertIn("text-align:left!important", note_style)
        self.assertNotIn("!important!important", note_style)
        self.assertNotIn("padding-left:4px", note_style)

        # 旧版日前复盘（day-recap, source_faithful=True）同样保留显式对齐，实时表不加 !important。
        legacy_sheet = openpyxl.Workbook().active
        legacy_sheet.title = MODULE.SHEET_NAME
        legacy_sheet["A1"] = "汕头"
        legacy_sheet["A1"].alignment = Alignment(horizontal="right", vertical="bottom")
        legacy_table = MODULE._table_model(legacy_sheet, "A1:B1", [])
        recap_block = _prepare_appendix_for_display(
            legacy_table, "day_ahead", source_faithful_day_recap=True
        )["blocks"][0]
        realtime_block = _prepare_appendix_for_display(
            legacy_table, "realtime"
        )["blocks"][0]
        recap_style = recap_block["rows"][0]["cells"][0]["style"]
        realtime_style = realtime_block["rows"][0]["cells"][0]["style"]
        self.assertIn("text-align:right!important", recap_style)
        self.assertIn("vertical-align:bottom!important", recap_style)
        self.assertIn("padding-right:4px", recap_style)
        self.assertNotIn("text-align:right!important", realtime_style)


class OperationTests(unittest.TestCase):
    def test_legacy_basic_info_rows_include_the_new_haimen_units(self):
        sheet = openpyxl.Workbook().active
        sheet.title = "基础信息"
        for row, plant in ((14, "汕头"), (19, "海门"), (26, "东莞"), (32, "清远")):
            sheet.cell(row, 1, plant)
        for offset, status in enumerate(
            ("运行", "备用", "供热", "备用", "调试", "调试")
        ):
            sheet.cell(20 + offset, 3, status)
        workbook = sheet.parent
        operations = MODULE._operations(workbook)
        self.assertIn("#5、#6机组调试", operations["海门厂"])


if __name__ == "__main__":
    unittest.main()
