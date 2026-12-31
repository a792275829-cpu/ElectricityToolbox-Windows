"""Synthetic workbook parity for the Rust market report readers."""
from datetime import date, time
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import openpyxl

TOOLBOX_TEST_TAGS = ()
PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT), str(PROJECT.parents[2])]
from gd_power_report import full_day_clearing_xlsx as full_day
from shared.native.excel import native_binary, excel_session


def compare(test, operation):
    with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="python"):
        reference = operation()
    with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="rust"), excel_session():
        result = operation()
    test.assertEqual(result, reference)
    return result


@unittest.skipUnless(native_binary(), "build native/price-xlsx first")
class DayMetricsTests(unittest.TestCase):
    def test_capacity_fallback_parent_and_total_priority(self):
        from gd_power_report import company_clearing_xlsx as report
        sheet = openpyxl.Workbook().active
        sheet["A7"] = "分 公司火电"
        sheet["B2"], sheet["B4"], sheet["B7"] = "日前出清", "电量", "3.1"
        sheet["C2"], sheet["C4"], sheet["C7"] = "当日合计", "电能电费", "-4.3"
        sheet["D4"], sheet["D7"] = "容量电费", 1.25
        sheet["E4"], sheet["E7"] = "容量电费", 900
        for parent, valid in ((None, True), ("单位：万元", True), (date(2026, 2, 1), True),
                              ("2026/2/1", True), ("2026.2.30", False), ("旧当日合计", False),
                              ("  ", False), (0, False), (False, False)):
            with self.subTest(parent=parent):
                sheet["D3"] = parent
                result = compare(self, lambda: report._day_ahead_summary_metrics(sheet))
                self.assertEqual(result["capacity_fee"], 1.25 if valid else 900)
        sheet["D3"], sheet["D7"] = "当日合计", "#N/A"
        self.assertIsNone(compare(self, lambda: report._day_ahead_summary_metrics(sheet))["capacity_fee"])

    def test_energy_threshold_is_separate_from_fee_divisor(self):
        from gd_power_report import company_clearing_xlsx as report
        sheet = openpyxl.Workbook().active
        sheet["A5"] = "火电机组合计"
        sheet["B1"], sheet["B2"] = "日前出清", "电量"
        sheet["C1"], sheet["C2"], sheet["C5"] = "当日合计", "电能量电费", 100
        for energy in (0, 1e-10, -1e-9, 1e-310, False, "#DIV/0!", "12.75"):
            with self.subTest(energy=energy):
                sheet["B5"] = energy
                metrics = compare(self, lambda: report._day_ahead_summary_metrics(sheet))
                if energy == 1e-10:
                    self.assertIsNone(metrics["energy"])
                    self.assertIsNotNone(metrics["long_term_energy_price"])


@unittest.skipUnless(native_binary(), "build native/price-xlsx first")
class RealtimeMetricsTests(unittest.TestCase):
    def test_shifted_headers_aliases_and_zero_deviations(self):
        from gd_power_report import company_clearing_xlsx as report
        sheet = openpyxl.Workbook().active
        sheet["A70"] = date(2026, 2, 1)
        sheet["A70"].number_format = '"分公司实时出清复盘"yyyy/m/d'
        sheet["A75"], sheet["A76"] = "分 公 司火电", "分公司"
        sheet["B70"], sheet["C70"] = "实时出清", None
        sheet.merge_cells("B70:C70")
        sheet["D70"], sheet["E70"], sheet["G70"] = "日前出清", "实时偏差", "实际上网偏差"
        sheet.merge_cells("E70:F70")
        sheet.merge_cells("G70:H70")
        for col, name in enumerate(("电量", "电价", "电价", "电量", "收益", "电量", "收益",
                                    "电能均价", "电能电价", "电能电价", "综合电价"), 2):
            sheet.cell(73, col, name)
        for col, value in enumerate((42, 220, 210, 0, -2, 3.1, 4, 0, "#N/A", 999, 300), 2):
            sheet.cell(75, col, value)
        read = lambda: report._summary_cards(sheet, {}, realtime=True)
        cards = compare(self, read)
        self.assertEqual([c["value"] for c in cards], [42, 220, 0, 300, 0, -2, 3.1, 4])
        self.assertEqual(cards[1]["delta"], 10)
        sheet["J75"], sheet["C75"] = 123, 1e-10
        cards = compare(self, read)
        self.assertTrue(cards[1]["pending"])
        self.assertIsNone(cards[1]["delta"])
        self.assertEqual(cards[2]["value"], 123)
        sheet["A75"], sheet["A76"] = "火电机组合计", None
        self.assertTrue(all(c["pending"] for c in compare(self, read)))

    def test_parent_anchor_before_window_and_day_boundary(self):
        from gd_power_report import company_clearing_xlsx as report
        sheet = openpyxl.Workbook().active
        sheet["A6"], sheet["A10"] = "新能源", "分公司"
        sheet["B63"] = "实时出清"
        sheet.merge_cells("B63:B67")
        sheet["B68"], sheet["A69"], sheet["B69"] = "电量", "分公司", 35
        @report.reuse_workbook_inputs
        def read():
            cards = report._summary_cards(sheet, {}, realtime=True)
            return cards[0]["value"], report._find_company_summary_row(sheet)
        self.assertEqual(compare(self, read), (35, None))


@unittest.skipUnless(native_binary(), "build native/price-xlsx first")
class OperationsAndEnergyTests(unittest.TestCase):
    def test_operation_groups_end_at_other_labels_and_keep_status_order(self):
        from gd_power_report import company_clearing_xlsx as report

        sheet = openpyxl.Workbook().active
        sheet.title = "基础信息"
        sheet["A1"] = " 汕头 "
        sheet["B2"], sheet["C2"] = "# 4 机组", "备用"
        sheet["B3"], sheet["C3"] = "甲机组", "运行"
        sheet["B4"], sheet["C4"] = "#\t２机组", "备用"
        sheet["B5"], sheet["C5"] = "合计", "跳过"
        sheet["A6"], sheet["B6"], sheet["C6"] = "其他", "#5机组", "跳过"
        sheet["B7"], sheet["C7"] = "#6机组", "跳过"
        sheet["C15"], sheet["C20"], sheet["C25"] = "跳过", "运行", "调试"
        sheet["A40"] = "东莞厂"
        for row in range(41, 52):
            sheet.cell(row, 2, f"机组{row}")
            sheet.cell(row, 3, "运行" if row == 51 else "备用")
        sheet["B151"], sheet["C151"] = "机组", "跳过"
        self.assertEqual(compare(self, lambda: report._operations(sheet.parent)), {
            "汕头厂": "#1机组应急备用；#4、#\t２机组备用；甲机组运行。",
            "海门厂": "#1机组运行；#6机组调试。",
            "东莞厂": "一、二、三、四、五、六、七、八、九、十套机组备用；11套机组运行。",
        })

    def test_operation_reads_unit_on_plant_label_row_and_defaults_missing_shantou_units(self):
        from gd_power_report import company_clearing_xlsx as report

        sheet = openpyxl.Workbook().active
        sheet.title = "基础信息"
        sheet["A6"], sheet["B6"], sheet["C6"] = "汕头", "#3", "运行"
        sheet["A7"], sheet["B7"], sheet["C7"] = "海门", "合计", "/"
        sheet["B8"], sheet["C8"] = "#3", "检修"
        sheet["A14"], sheet["B14"], sheet["C14"] = "东莞", "合计", "/"
        sheet["B15"], sheet["C15"] = "#1,2", "备用"
        sheet["B16"], sheet["C16"] = "#3,4", "备用"
        sheet["B17"], sheet["C17"] = "#5,6", "备用"
        self.assertEqual(compare(self, lambda: report._operations(sheet.parent)), {
            "汕头厂": "#1、#2机组应急备用；#3机组运行。",
            "海门厂": "#3机组检修。",
            "东莞厂": "一、二、三套机组备用。",
        })

    def test_capacity_uses_first_label_and_three_cells_to_its_right(self):
        from gd_power_report import company_clearing_xlsx as report

        sheet = openpyxl.Workbook().active
        sheet.title = "基础信息"
        sheet["B201"], sheet["C201"] = "必开总容量", 9000
        sheet["AX20"], sheet["AY20"] = "必开机组容量", 5000
        read = lambda: report._must_run_capacity(sheet.parent)
        self.assertIsNone(compare(self, read))
        sheet["D18"], sheet["E18"], sheet["F18"] = "必 开\n总容量", False, -12
        sheet["G18"] = "1_250"
        sheet["B19"], sheet["C19"] = "必开机组容量", 9000
        self.assertEqual(compare(self, read), 125)
        sheet["G18"] = 0
        self.assertEqual(compare(self, read), 0)
        sheet["G18"] = "#N/A"
        sheet["H18"] = 1000
        self.assertIsNone(compare(self, read))

    @staticmethod
    def realtime_workbook():
        sheet = openpyxl.Workbook().active
        sheet.title = "新"
        sheet["A68"] = date(2026, 5, 31)
        sheet["E68"] = "实时"
        sheet.merge_cells("E68:F68")
        sheet["F70"], sheet["G70"], sheet["H70"] = "电量", "电能均价", "电能电价"
        sheet["A71"], sheet["A72"] = "分公司 火电", "分公司\n新能源"
        sheet["F71"], sheet["G71"], sheet["H71"] = 100, 888, 200
        sheet["F72"], sheet["G72"], sheet["H72"] = 300, 999, 400
        return sheet.parent

    def test_weighted_totals_reject_ambiguous_rows_missing_prices_and_cancelled_energy(self):
        from gd_power_report import company_clearing_xlsx as report

        workbook = self.realtime_workbook()
        sheet = workbook.active
        read = lambda: report._realtime_energy_totals(sheet)
        self.assertEqual(compare(self, read), (350, 140))
        for label in ("分公司新能源", "分公司火电"):
            sheet["A73"] = label
            self.assertEqual(compare(self, read), (None, None))
        sheet["A73"] = None
        sheet["H72"] = "#DIV/0!"
        self.assertEqual(compare(self, read), (None, None))
        sheet["F72"] = 1e-10
        self.assertEqual(compare(self, read), (200, 20))
        sheet["F72"], sheet["H72"] = -100, 400
        self.assertEqual(compare(self, read), (None, None))
        sheet["F72"] = False
        self.assertEqual(compare(self, read), (None, None))

    def test_saved_daily_report_uses_new_kernels_without_changing_workbook(self):
        from gd_power_report import company_clearing_xlsx as report

        workbook = self.realtime_workbook()
        sheet = workbook.active
        sheet["A4"], sheet["A6"], sheet["A10"] = "日前市场简析", date(2026, 6, 1), "分公司"
        sheet["D8"], sheet["D9"], sheet["D10"] = "日前出清", "电量", 250
        sheet["E8"], sheet["E9"], sheet["E10"] = "当日合计", "电能电费", 12.5
        sheet["F8"], sheet["F9"], sheet["F10"] = "日前出清", "电价", 225
        sheet["H72"].number_format = "0.00"
        basic = workbook.create_sheet("基础信息")
        basic["A18"], basic["B19"], basic["C19"] = "海门", "#6机组", "运行"
        basic["A20"] = "容量统计"
        basic["B90"], basic["C90"], basic["T90"] = "必开总容量", 1250, "备注"
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "合成日报.xlsx"
            workbook.save(path)
            original = path.read_bytes()
            with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="python"):
                reference = report.parse_daily_report_workbook(path)
            day_cards = {card["label"]: card["value"] for card in reference["market"]["day_ahead"]}
            self.assertEqual(day_cards["必开机组容量"], 125)
            statuses = {row["unit"]: row["statuses"] for row in reference["operations"]["rows"]}
            self.assertEqual(statuses["海门厂"][0], "#6机组运行。")
            for mode in ("rust", "auto"):
                with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND=mode), \
                        patch.object(report, "native_session_ready", return_value=True), \
                        patch.object(report, "invoke", wraps=report.invoke) as invoke:
                    self.assertEqual(report.parse_daily_report_workbook(path), reference)
                    actions = [call.args[1] for call in invoke.call_args_list]
                    self.assertIn("must_run_capacity", actions)
                    for action in ("report_operations", "realtime_energy"):
                        if mode == "rust":
                            self.assertIn(action, actions)
                        else:
                            self.assertNotIn(action, actions)
                    self.assertEqual(actions.count("report_timeline"), 1)
            self.assertEqual(path.read_bytes(), original)
            reopened = openpyxl.load_workbook(path, data_only=True)
            try:
                self.assertEqual(reopened.sheetnames, ["新", "基础信息"])
                self.assertEqual(reopened.active["H72"].value, 400)
                self.assertEqual(reopened.active["H72"].number_format, "0.00")
                self.assertEqual(reopened["基础信息"]["C90"].value, 1250)
            finally:
                reopened.close()


@unittest.skipUnless(native_binary(), "build native/price-xlsx first")
class StrategyProfitTests(unittest.TestCase):
    def setUp(self):
        self.sheet = sheet = openpyxl.Workbook().active
        self.day = sheet["A6"] = date(2026, 6, 1)
        sheet["A7"], sheet["A10"] = "单位：万元", "分公司"
        sheet["B8"], sheet["C9"] = "日前偏差 (较中长期)", "边际贡献"
        sheet.merge_cells("B8:C8")
        sheet["A11"], sheet["A14"] = "海门", "汕头厂"
        sheet.merge_cells("A11:A13")
        sheet.merge_cells("A14:A15")
        for row, (unit, value) in enumerate(((2, -4), (1, 2), (3, "／"), (1, 0), (2, 21)), 11):
            sheet.cell(row, 2, f"#{unit}机组")
            sheet.cell(row, 3, value)
        self.strategies = [dict(plant=p, text="各机组收益为：1万元与2万元。")
                           for p in ("海门厂", "汕头厂")]

    def read(self):
        from gd_power_report import company_clearing_xlsx as report
        return compare(self, lambda: report._sync_strategy_profits(self.strategies, self.sheet, self.day))

    def test_saved_daily_report_uses_all_three_kernels_without_changes_to_input(self):
        from gd_power_report import company_clearing_xlsx as report
        sheet = self.sheet
        sheet.title = "新快报"
        sheet["A4"] = "日前市场简析"
        sheet["D8"], sheet["D9"], sheet["D10"] = "日前出清", "电量", 250
        sheet["E8"], sheet["E9"], sheet["E10"] = "当日合计", "电能电费", 12.5
        sheet["E10"].number_format = "0.00"
        sheet["A68"] = date(2026, 5, 31)
        sheet["D69"], sheet["D70"], sheet["A71"], sheet["D71"] = "实时", "电量", "分公司", 222
        sheet["AF1"] = "备注"
        quick = sheet.parent.create_sheet("快报")
        quick["A2"] = self.day
        quick["A4"] = "日前市场简析\n各厂报价策略与收益\n海门厂：各机组收益为：1万元与2万元。"
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "合成日报.xlsx"
            sheet.parent.save(path)
            original = path.read_bytes()
            with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="python"):
                reference = report.parse_daily_report_workbook(path)
            self.assertEqual(reference["strategies"][0]["text"], "各机组收益为：2万元与-4万元。")
            self.assertEqual(reference["day_ahead"]["cards"][2]["value"], 50)
            self.assertEqual(reference["realtime"]["cards"][0]["value"], 222)
            for mode in ("rust", "auto"):
                with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND=mode), \
                        patch.object(report, "native_session_ready", return_value=True), \
                        patch.object(report, "invoke", wraps=report.invoke) as invoke:
                    self.assertEqual(report.parse_daily_report_workbook(path), reference)
                    actions = [call.args[1] for call in invoke.call_args_list]
                    for action in ("day_metrics", "realtime_metrics", "strategy_profits"):
                        self.assertIn(action, actions)
                    self.assertEqual(actions.count("report_timeline"), 1)
            self.assertEqual(path.read_bytes(), original)
            reopened = openpyxl.load_workbook(path, data_only=True)
            try:
                self.assertEqual(reopened.sheetnames, ["新快报", "快报"])
                self.assertEqual(reopened.active["E10"].value, 12.5)
                self.assertEqual(reopened.active["E10"].number_format, "0.00")
            finally:
                reopened.close()

    def test_reordered_units_and_independent_plant_rejection(self):
        self.assertEqual([item["text"] for item in self.read()],
                         ["各机组收益为：2万元与-4万元。", "各机组收益为：0万元与21万元。"])
        for unit, value in (("#1机组", "/"), ("#7机组", None), ("#3机组", True),
                            ("#3机组", "1"), ("#3机组", 1e12), ("#3机组", -3)):
            with self.subTest(unit=unit, value=value):
                self.sheet["B13"], self.sheet["C13"] = unit, value
                values = self.read()
                self.assertEqual(values[0], self.strategies[0])
                self.assertEqual(values[1]["text"], "各机组收益为：0万元与21万元。")

    def test_ambiguous_column_and_missing_middle_unit(self):
        self.sheet["D8"], self.sheet["D9"] = "日前偏差", "边际贡献"
        self.assertEqual(self.read(), self.strategies)
        self.sheet["D9"] = None
        self.sheet["C11"], self.sheet["C13"] = None, -3
        self.assertEqual(self.read()[0], self.strategies[0])
        self.day = date(2026, 6, 2)
        self.assertEqual(self.read(), self.strategies)


@unittest.skipUnless(native_binary(), "build native/price-xlsx first")
class ReconcileTests(unittest.TestCase):
    def test_comparison_basis_pending_and_operation_precedence(self):
        from gd_power_report import pipeline
        report = dict(day_ahead=dict(cards=[
            dict(label="含中长期电能电价", value=15, price_basis="day_fee", delta=123),
            dict(label="含容量综合电价", value=0, price_basis="day_fee"),
            dict(label="日前出清电量", value=44, pending=True, delta=9)]),
            market=dict(day_ahead=[dict(label="全省日前均价", value=-4, source_kind="website")]),
            report_date_label="1月1日", operations=dict(dates=["1月1日", "12月31日"], rows=[
                dict(unit="甲", statuses=["停备。", "备 用"]),
                dict(unit="乙", statuses=["停机", "无对比数据"]),
                dict(unit="丙", statuses=["运行", "与前一日运行方式一致。"])]))
        previous = dict(cards=[
            dict(label="含中长期电能电价", value=16, price_basis="other"),
            dict(label="含容量综合电价", value=-1, price_basis="day_fee"),
            dict(label="日前出清电量", value=3)],
            market_cards=[dict(label="全省日前均价", value=2), dict(label="全省日前均价", value=3),
                          dict(label="全省日前均价", value=50, pending=True)],
            report_date_label="12月31日", operations={"甲": "运行", "乙": "备用"})
        check = lambda: pipeline._compare_previous_day(report, previous)
        cards, market, operations = compare(self, check)
        self.assertEqual([c["delta"] for c in cards], [None, 1, 9])
        self.assertEqual(market[0]["delta"], -7)
        self.assertEqual(operations["rows"][0]["statuses"], ["与前一日运行方式一致。", "备 用"])
        report["operations"]["dates"] = ["1月2日", "1月1日"]
        self.assertEqual(compare(self, check)[2]["rows"][0]["statuses"], ["停备。", "运行"])

    def test_total_boundary_and_diagnostics(self):
        from gd_power_report import pipeline
        report = dict(realtime=dict(cards=[dict(label="实时出清电量", pending=True, value=0),
                                           dict(label="实时出清电量", value=100)]))
        def check():
            try:
                return pipeline._check_realtime_detail_totals(report, rows)
            except ValueError as exc:
                return str(exc)
        for n in (49, 51, 48.999, 51.0001):
            rows = [dict(realtime=n), dict(realtime=50)]
            result = compare(self, check)
            self.assertEqual(isinstance(result, tuple), n in (49, 51))
        report["realtime"]["cards"] = []
        self.assertIn("缺少分公司", compare(self, check))


@unittest.skipUnless(native_binary(), "build native/price-xlsx first")
class TimelineTests(unittest.TestCase):
    def test_time_rows_and_shifted_boundaries(self):
        from gd_power_report import company_clearing_xlsx as report
        sheet = openpyxl.Workbook().active
        sheet["A5"] = date(2026, 2, 1)
        sheet["A8"] = date(2026, 2, 2)
        sheet["A8"].number_format = '"分公司日前出清复盘"yyyy/m/d'
        for h in range(24):
            row = 55 + h
            sheet.cell(row, 1, time(h) if h % 2 else f"{h}:00")
            sheet.cell(row, 2, h + 1)
            sheet.cell(row, 3, 2.5 * h)
        sheet["A79"] = "合计"
        sheet["A80"] = "实时市场简析"
        sheet["A82"] = date(2026, 2, 1)
        sheet["A83"] = date(2026, 1, 31)
        sheet["A83"].number_format = '"分公司实时出清复盘"yyyy/m/d'
        for row in range(84, 105):
            sheet.cell(row, 17, "附表")
        sheet["A106"], sheet["B106"] = "01:00", 999
        self.assertEqual(compare(self, lambda: report._appendix_ranges(sheet)), ("A8:Q79", "A83:Q104"))
        series = compare(self, lambda: report._series(sheet, 2, 3))
        self.assertEqual(series["energy"], list(range(1, 25)))
        sheet["A55"], sheet["A60"] = "bad", "5:59:00"
        series = compare(self, lambda: report._series(sheet, 2, 3))
        self.assertIsNone(series["energy"][0])
        self.assertEqual(series["energy"][5], 6)

    def test_scoped_cache_isolation_and_zero_series(self):
        from gd_power_report import company_clearing_xlsx as report
        sheet = openpyxl.Workbook().active
        sheet["A8"], sheet["B8"], sheet["C8"] = "0:00", 1e-10, -2
        @report.reuse_workbook_inputs
        def run():
            series = report._series(sheet, 2, 3)
            series["energy"][0] = 800
            report._appendix_ranges(sheet)
            return report._series(sheet, 2, 3)
        with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="rust"), patch.object(
            report, "invoke", wraps=report.invoke
        ) as calls, excel_session():
            self.assertIsNone(run()["energy"][0])
            self.assertEqual(calls.call_count, 1)
            sheet["B8"] = 10
            self.assertEqual(run()["energy"][0], 10)
            self.assertEqual(calls.call_count, 2)



@unittest.skipUnless(native_binary(), "build native/price-xlsx first")
class FullDayTests(unittest.TestCase):
    def build(self):
        book = openpyxl.Workbook()
        sheet = book.active
        sheet.title = "新"
        sheet["A6"] = sheet["A100"] = date(2026, 1, 1)
        sheet["A100"].number_format = '"分公司全天出清明细"yyyy/m/d'
        sheet["A101"] = "时刻"
        for first, name in ((2, "甲"), (6, "乙")):
            sheet.cell(101, first, name)
            sheet.merge_cells(start_row=101, end_row=101, start_column=first, end_column=first + 3)
            for i, label in enumerate(("日前出清", "实时出清")):
                column = first + 2 * i
                sheet.cell(102, column, label)
                sheet.merge_cells(start_row=102, end_row=102, start_column=column, end_column=column + 1)
                sheet.cell(103, column, "电量")
                sheet.cell(103, column + 1, "电价")
        for offset in range(25):
            sheet.cell(104 + offset, 1, time(offset) if offset < 24 else "全天合计")
            for col in range(2, 10):
                sheet.cell(104 + offset, col, offset * 10 + col)
        sheet["B104"], sheet["D104"], sheet["F104"] = " 0.25 ", "#DIV/0!", False
        sheet["A105"] = "01：00"
        return book

    def check(self, book):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "全天.xlsx"
            book.save(path)
            original = path.read_bytes()
            result = compare(self, lambda: full_day.read_full_day_clearing_table(path, date(2026, 1, 1)))
            self.assertEqual(original, path.read_bytes())
            return result

    def test_merged_headers_numbers_and_warnings(self):
        result = self.check(self.build())
        self.assertFalse(result["pending"])
        self.assertEqual(result["groups"], ["甲", "乙"])
        self.assertEqual(result["raw_values"][0][0], 0.25)
        self.assertEqual([w["cell"] for w in result["source_warnings"]], ["D104", "F104"])
        self.assertEqual(result["source_range"], "A101:I128")

    def test_pending_reasons(self):
        for key, value in (("A100", None), ("A200", "分公司全天出清明细2026.1.1"),
                           ("A105", "1:59"), ("A104", None), ("A128", None),
                           ("B103", "电价"), ("I103", None), ("B101", None)):
            with self.subTest(cell=key):
                book = self.build()
                book.active[key] = value
                self.assertTrue(self.check(book)["pending"])
        book = self.build()
        book.active.row_dimensions[110].hidden = True
        self.assertTrue(self.check(book)["pending"])
        book = self.build()
        book.active.merge_cells("C108:D108")
        self.assertTrue(self.check(book)["pending"])
