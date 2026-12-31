from __future__ import annotations

import shutil
import re
from zipfile import ZipFile, ZIP_DEFLATED
import tempfile
import unittest
from pathlib import Path

from docx import Document
from openpyxl import Workbook, load_workbook

TOOLBOX_TEST_TAGS = ()

from generate_red_marked_report import (
    LOCAL_TEMPLATE_PATH,
    build_spot_deviation_texts,
    fill_daily_clearing_table,
    fill_spot_deviation_analysis,
    load_daily_clearing_inputs,
    _ClearingWorkbookSnapshot,
    _document_row_index,
    FIRE_COLUMNS, RENEWABLE_COLUMNS, _energy_price, _weighted_price,
)


def _build_workbook(path: Path) -> None:
    workbook = Workbook()
    brief = workbook.active
    brief.title = "快报"

    fire_rows = {
        7: ("分公司", None),
        8: ("汕头", "合计"),
        13: ("海门", "合计"),
        19: ("东莞", "合计"),
        25: ("清远", "合计"),
    }
    for row, (label, sublabel) in fire_rows.items():
        brief.cell(row, 1, label)
        if sublabel:
            brief.cell(row, 2, sublabel)
    for row, sublabel in ((9, "#1机组"), (10, "#2机组"), (11, "#3机组")):
        brief.cell(row, 2, sublabel)

    # 分公司行：总电费/容量电费/上网电量/综合电价
    brief.cell(7, 13, 350)
    brief.cell(7, 31, 12)
    brief.cell(7, 10, 605)
    brief.cell(7, 12, 640)
    brief.cell(7, 15, 19)

    def fire(row: int, *, long_term, price, day, day_price, real, real_price, online,
             fee, capacity, composite, long_income, spot) -> None:
        brief.cell(row, 4, long_term)
        brief.cell(row, 5, price)
        brief.cell(row, 6, day)
        brief.cell(row, 7, day_price)
        brief.cell(row, 8, real)
        brief.cell(row, 9, real_price)
        brief.cell(row, 10, online)
        brief.cell(row, 13, fee)
        brief.cell(row, 15, long_income)
        brief.cell(row, 27, spot)
        brief.cell(row, 12, composite)
        brief.cell(row, 31, capacity)

    fire(8, long_term=100, price=400, day=200, day_price=500, real=210, real_price=600,
         online=205, fee=100, capacity=5, composite=700, long_income=4, spot=10)
    fire(13, long_term=150, price=410, day=250, day_price=520, real=260, real_price=610,
         online=300, fee=200, capacity=6, composite=600, long_income=8, spot=99)
    fire(19, long_term=60, price=420, day=90, day_price=530, real=95, real_price=620,
         online=100, fee=50, capacity=1, composite=650, long_income=5, spot=30)
    fire(25, long_term=40, price=430, day=None, day_price=None, real=None, real_price=None,
         online=None, fee=10, capacity=0, composite=400, long_income=2, spot=None)
    brief.cell(25, 10).value = "/"
    brief.cell(25, 6).value = "/"

    # 海门的现货偏差收益取三项偏差边际贡献之和（R + U + X）
    brief.cell(13, 18, 20)
    brief.cell(13, 21, -2)
    brief.cell(13, 24, 3)

    brief.cell(28, 1, "新能源")
    brief.cell(28, 2, "市场出清及日清分")
    brief.cell(31, 1, "分公司")
    brief.cell(32, 1, "汕头海风")
    brief.cell(33, 1, "鮀莲光伏")
    brief.cell(34, 1, "归湖光伏")
    brief.cell(31, 3, 10)
    brief.cell(31, 5, 20)
    brief.cell(31, 6, 372)
    brief.cell(31, 7, 30)
    brief.cell(31, 8, 100)
    brief.cell(31, 9, 25)
    brief.cell(31, 10, 200)
    brief.cell(31, 11, 100)
    brief.cell(31, 13, 300)
    brief.cell(31, 14, -3)
    brief.cell(31, 15, 5)
    brief.cell(31, 16, -2)
    brief.cell(31, 19, 7)
    brief.cell(31, 20, -4)
    brief.cell(31, 21, 900)
    brief.cell(31, 22, -36)
    brief.cell(31, 23, -1)
    brief.cell(31, 24, 500)
    brief.cell(31, 25, -2)
    brief.cell(31, 28, -9)

    company = workbook.create_sheet("分公司")
    company.cell(6, 1, "分公司火电")
    company.cell(6, 2, 504.6062)
    company.cell(6, 6, 190.97)
    company.cell(6, 7, 5794.5917)
    company.cell(6, 8, 278.93)
    company.cell(6, 11, 145.43)
    company.cell(6, 13, -93.45)
    company.cell(6, 14, 44.71)

    for name, low, high in (("汕头", 700, 765.49), ("海门", -60, 900), ("东莞", -50, 800)):
        sheet = workbook.create_sheet(name)
        # 日前/实时两组标签分列不同行，值刻意不同：报告句取实时行，不能误取日前行。
        sheet.cell(12, 3, "日前最低价")
        sheet.cell(12, 4, low - 10)
        sheet.cell(13, 3, "日前最高价")
        sheet.cell(13, 4, high + 300)
        sheet.cell(14, 3, "实时最低价")
        sheet.cell(14, 4, low)
        sheet.cell(15, 3, "实时最高价")
        sheet.cell(15, 4, high)

    workbook.save(path)


class DailyClearingFillTests(unittest.TestCase):
    def test_snapshot_refuses_nonempty_data_beyond_its_supported_width(self):
        book = load_workbook(self.workbook_path)
        book.active.cell(1, 257, "unhandled data")
        book.save(self.workbook_path)
        book.close()
        original = self.workbook_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "超出第 256 列"):
            load_daily_clearing_inputs("2026-11-02", self.workbook_path)
        self.assertEqual(self.workbook_path.read_bytes(), original)

    def test_wide_unused_sheet_does_not_block_report_sheets(self):
        # 现场工作簿常带「市场购电用户曲线比例」这类宽表；报告并不读它，
        # 不能因为整簿物化时的宽度校验让整份早报失败（0.1.42 现场即因此中断）。
        book = load_workbook(self.workbook_path)
        curve = book.create_sheet("市场购电用户曲线比例")
        curve.cell(1, 300, 0.42)
        book.save(self.workbook_path)
        book.close()
        data = load_daily_clearing_inputs("2026-11-02", self.workbook_path)
        self.assertEqual(data["rows"], self.data["rows"])
        self.assertEqual(data["spot"], self.data["spot"])

    def test_wide_sheet_is_still_refused_when_actually_read(self):
        book = load_workbook(self.workbook_path)
        curve = book.create_sheet("市场购电用户曲线比例")
        curve.cell(1, 300, 0.42)
        book.save(self.workbook_path)
        book.close()
        with self.assertRaisesRegex(ValueError, "超出第 256 列"):
            _ClearingWorkbookSnapshot(self.workbook_path)["市场购电用户曲线比例"]

    def test_snapshot_uses_xml_extent_and_keeps_capacity_and_renewables(self):
        for dimension in (b'A1:A1', b'A1:XFD1048576', None):
            with self.subTest(dimension=dimension):
                target = self.workbook_path.with_name("dimension.xlsx")
                with ZipFile(self.workbook_path) as original, ZipFile(target, "w", ZIP_DEFLATED) as output:
                    for info in original.infolist():
                        data = original.read(info.filename)
                        if info.filename.startswith("xl/worksheets/"):
                            replacement = b'' if dimension is None else b'<dimension ref="' + dimension + b'"/>'
                            data = re.sub(rb'<dimension\b[^>]*/>', replacement, data)
                        output.writestr(info, data)
                before = target.read_bytes()
                data = load_daily_clearing_inputs("2026-11-02", target)
                self.assertEqual(data["rows"], self.data["rows"])
                self.assertEqual(data["spot"], self.data["spot"])
                self.assertEqual(len(data["rows"]), 11)
                self.assertEqual(dict(((name, unit), values) for name, unit, values in data["rows"])[("分公司火电", None)][23], "559")
                self.assertEqual(target.read_bytes(), before)

    def test_huadu_is_included_after_guihu_and_uses_same_renewable_logic(self):
        book = load_workbook(self.workbook_path)
        sheet = book["快报"]
        sheet["A35"] = "花都光伏"
        for row, energy, price, real_e, real_p, online, fee, mech_inc, spot_inc in [
            (31, 90, 589, 28, 317, 28, 334, 182, 160),
            (32, 10, 100, 0, 0, 0, 1, 0, 1),
            (33, 20, 200, 0, 0, 0, 4, 0, 4),
            (34, 10, 300, 0, 0, 0, 3, 0, 3),
            (35, 50, 900, 28, 317, 28, 11.3, 2.6, 8.8),
        ]:
            sheet.cell(row, 7).value = energy
            sheet.cell(row, 8).value = price
            sheet.cell(row, 9).value = real_e
            sheet.cell(row, 10).value = real_p
            sheet.cell(row, 11).value = online
            sheet.cell(row, 13).value = 410
            sheet.cell(row, 14).value = fee
            sheet.cell(row, 15).value = mech_inc
            sheet.cell(row, 16).value = 0
            sheet.cell(row, 28).value = spot_inc
        book.save(self.workbook_path)
        book.close()
        data = load_daily_clearing_inputs("2026-12-22", self.workbook_path)
        labels = [label for label, _, _ in data["rows"]]
        self.assertEqual(labels[labels.index("归湖") + 1], "花都")
        rows = {label: values for label, _, values in data["rows"]}
        # 分公司新能源行直接沿用快报合计，不再剔除花都重算
        self.assertEqual([rows["分公司新能源"][i] for i in (5, 6, 7, 8, 22)], ["90", "589", "28", "317", "334"])
        # 花都行按与其他新能源一致的列映射与公式取数：(11.3 - 2.6) / 28 * 1000 = 310.7 -> 311
        self.assertEqual(
            [rows["花都"][i] for i in (5, 6, 7, 8, 9, 11, 20, 21, 22, 23, 24)],
            ["50", "900", "28", "317", "28", "3", "9", "9", "11", "311", "410"],
        )

        document = Document(LOCAL_TEMPLATE_PATH)
        filled = fill_daily_clearing_table(document.tables[0], data["rows"])
        self.assertEqual(filled, 12)
        target = Path(self._directory.name) / "with_huadu.docx"
        document.save(target)
        saved_table = Document(target).tables[0]
        guihu_idx = _document_row_index(saved_table, "归湖")
        huadu_idx = _document_row_index(saved_table, "花都")
        self.assertEqual(huadu_idx, guihu_idx + 1)
        self.assertEqual(saved_table.cell(huadu_idx, 4).text.strip(), "50")
        self.assertEqual(saved_table.cell(huadu_idx, 6).text.strip(), "28")
        self.assertEqual(saved_table.cell(huadu_idx, 22).text.strip(), "311")
        self.assertEqual(saved_table.cell(huadu_idx, 23).text.strip(), "410")

    def test_old_workbook_without_huadu_clears_huadu_row_to_slash(self):
        document = Document(LOCAL_TEMPLATE_PATH)
        table = document.tables[0]
        huadu_idx = _document_row_index(table, "花都")
        self.assertIsNotNone(huadu_idx)
        table.cell(huadu_idx, 6).text = "999"
        fill_daily_clearing_table(table, self.data["rows"])
        self.assertEqual(
            [table.cell(huadu_idx, c).text.strip() for c in range(2, 24)],
            ["/"] * 22,
        )

    def test_renewable_company_price_recomputes_when_huadu_div_zero_poisons_iferror(self):
        book = load_workbook(self.workbook_path)
        sheet = book["快报"]
        sheet["A35"] = "花都光伏"
        # 模拟 12.20 场景：花都日前电量为 0、日前电价为 #DIV/0!，源表分公司行公式 IFERROR(...,0) 返回 0
        sheet.cell(31, 7).value = 40
        sheet.cell(31, 8).value = 0
        for row, energy, price in [(32, 10, 100), (33, 20, 200), (34, 10, 300), (35, 0, "#DIV/0!")]:
            sheet.cell(row, 7).value = energy
            sheet.cell(row, 8).value = price
        book.save(self.workbook_path)
        book.close()
        data = load_daily_clearing_inputs("2026-12-20", self.workbook_path)
        rows = {label: values for label, _, values in data["rows"]}
        # (10*100 + 20*200 + 10*300) / 40 = 200
        self.assertEqual(rows["分公司新能源"][6], "200")
        self.assertEqual(rows["花都"][6], "/")

    def test_excel_errors_do_not_become_zero_anywhere_in_table(self) -> None:
        for error in ("#DIV/0!", "#VALUE!", "#N/A", None):
            with self.subTest(error=error):
                book = load_workbook(self.workbook_path)
                sheet = book["快报"]
                for row in (7, 8, 9, 10, 11, 13, 19, 25):
                    for column in FIRE_COLUMNS.values():
                        sheet.cell(row, column).value = error
                for row in (31, 32, 33, 34):
                    for column in RENEWABLE_COLUMNS.values():
                        sheet.cell(row, column).value = error
                book.save(self.workbook_path)
                book.close()
                data = load_daily_clearing_inputs("2026-11-02", self.workbook_path)
                for label, sub, values in data["rows"]:
                    self.assertEqual(set(values.values()), {"/"}, (error, label, sub, values))
                document = Document(LOCAL_TEMPLATE_PATH)
                fill_daily_clearing_table(document.tables[0], data["rows"])
                target = Path(self._directory.name) / "all_errors.docx"
                document.save(target)
                table = Document(target).tables[0]
                for label, sub, values in data["rows"]:
                    row = _document_row_index(table, label, sub)
                    self.assertIsNotNone(row)
                    for column in values:
                        self.assertEqual(table.cell(row, column - 1).text.strip(), "/",
                                         (label, sub, column))

    def test_missing_components_propagate_to_derived_values(self) -> None:
        self.assertIsNone(_energy_price(100, None, 200))
        self.assertIsNone(_weighted_price([(100, None), (200, 500)]))
        self.assertIsNone(_weighted_price([(None, 400), (200, 500)]))
        self.assertEqual(_weighted_price([(0, None), (200, 500)]), 500)
        self.assertIsNone(_weighted_price([(750.240066521406, 400), (-750.240066521407, 500)]))
        self.assertAlmostEqual(_weighted_price([(0.000001, 500)]), 500)
        book = load_workbook(self.workbook_path)
        sheet = book["快报"]
        sheet.cell(8, FIRE_COLUMNS["中长期收益"]).value = "#DIV/0!"
        sheet.cell(31, RENEWABLE_COLUMNS["中长期收益"]).value = "#DIV/0!"
        book.save(self.workbook_path)
        book.close()
        data = load_daily_clearing_inputs("2026-11-02", self.workbook_path)
        rows = {(label, sub): values for label, sub, values in data["rows"]}
        self.assertEqual(rows[("汕头", None)][21], "/")
        self.assertEqual(rows[("分公司新能源", None)][21], "/")

    def test_cancelling_energy_does_not_produce_huge_composite_price(self) -> None:
        book = load_workbook(self.workbook_path)
        sheet = book["快报"]
        for row in (10, 11):
            sheet.cell(row, FIRE_COLUMNS["总电费"]).value = 20
        for row, long_term, spot in ((10, 0, 0), (11, 750.240066521406, -750.240066521407)):
            sheet.cell(row, FIRE_COLUMNS["中长期电量"]).value = long_term
            sheet.cell(row, FIRE_COLUMNS["现货电量"]).value = spot
        book.save(self.workbook_path)
        book.close()
        data = load_daily_clearing_inputs("2026-11-02", self.workbook_path)
        rows = {(label, sub): values for label, sub, values in data["rows"]}
        self.assertEqual(rows[("汕头", "#2#3")][24], "/")

    def test_zero_or_missing_online_energy_displays_slash_in_saved_report(self) -> None:
        for online in (0, None, "#DIV/0!"):
            with self.subTest(online=online):
                workbook = load_workbook(self.workbook_path)
                sheet = workbook["快报"]
                for row in (10, 11):
                    sheet.cell(row, 10).value = online
                    sheet.cell(row, 13).value = 20
                    sheet.cell(row, 31).value = 5
                    sheet.cell(row, 12).value = "#DIV/0!"
                workbook.save(self.workbook_path)
                workbook.close()
                data = load_daily_clearing_inputs("2026-11-02", self.workbook_path)
                rows = {(label, sub): values for label, sub, values in data["rows"]}
                self.assertEqual(rows[("汕头", "#2#3")][23], "/")
                document = Document(LOCAL_TEMPLATE_PATH)
                fill_daily_clearing_table(document.tables[0], data["rows"])
                target = Path(self._directory.name) / "zero_energy.docx"
                document.save(target)
                saved = Document(target)
                # 23 是写入适配层使用的逻辑列号，Word 单元格索引为 22。
                row_index = _document_row_index(saved.tables[0], "汕头", "#2#3")
                self.assertIsNotNone(row_index)
                self.assertEqual(saved.tables[0].cell(row_index, 22).text.strip(), "/")

    def test_valid_zero_energy_price_is_still_zero(self) -> None:
        from generate_red_marked_report import _energy_price, _clear_int

        self.assertEqual(_clear_int(_energy_price(10, 10, 100)), "0")

    def setUp(self) -> None:
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.workbook_path = Path(self._directory.name) / "出清情况（分公司2026.11.2）.xlsx"
        _build_workbook(self.workbook_path)
        self.data = load_daily_clearing_inputs("2026-11-02", self.workbook_path)
        self.rows = {(label, sub): values for label, sub, values in self.data["rows"]}

    def test_company_spot_income_sums_plants(self) -> None:
        # 汕头 10 + 海门 (20 - 2 + 3) + 东莞 30 = 61；分公司自身 AA 列 99 不参与
        self.assertEqual(self.rows[("分公司火电", None)][20], "61")
        self.assertEqual(self.rows[("汕头", None)][20], "10")
        self.assertEqual(self.rows[("海门", None)][20], "21")
        self.assertEqual(self.rows[("东莞", None)][20], "30")
        self.assertEqual(self.rows[("清远", None)][20], "/")

    def test_company_total_fee_and_headers_follow_plant_sum(self) -> None:
        values = self.rows[("分公司火电", None)]
        self.assertEqual(values[22], "360")  # 100 + 200 + 50 + 10
        self.assertEqual(values[19], "19")
        self.assertEqual(values[21], "80")  # 61 + 19
        self.assertEqual(values[9], "605")
        self.assertEqual(values[23], "559")  # (350-12)/605*1000
        self.assertEqual(values[24], "640")

    def test_qingyuan_row_keeps_slash_for_undefined_price(self) -> None:
        values = self.rows[("清远", None)]
        self.assertEqual(values[9], "/")
        self.assertEqual(values[20], "/")
        self.assertEqual(values[21], "2")
        self.assertEqual(values[23], "/")
        self.assertEqual(values[24], "400")

    def test_renewable_row_uses_mechanism_columns(self) -> None:
        values = self.rows[("分公司新能源", None)]
        self.assertEqual(values[9], "100")
        self.assertEqual(values[10], "10")
        self.assertEqual(values[11], "5")
        self.assertEqual(values[12], "7")
        self.assertEqual(values[21], "-11")
        self.assertEqual(values[23], "-80")  # (-3 - 5) / 100 * 1000

    def test_spot_deviation_texts_use_company_sheet(self) -> None:
        spot = self.data["spot"]
        self.assertAlmostEqual(spot["loadRate"], 47.8, places=3)
        # 节点电价取「实时最低价／实时最高价」两行；若误取日前行会是 -70／1200。
        self.assertEqual(spot["minPrice"], -60)
        self.assertEqual(spot["maxPrice"], 900)
        realtime, actual = build_spot_deviation_texts(spot)
        self.assertTrue(realtime.startswith("南方分公司实时出清电量5795万千瓦时"))
        self.assertIn("偏差电量（较日前）145.43万千瓦时", realtime)
        self.assertIn("平均运行负荷率47.8%", realtime)
        self.assertIn("最低节点电价-60元/MWh，最高节点电价900元/MWh", realtime)
        self.assertIn("加权均价为278.93元/MWh（日前：190.97元/MWh）", realtime)
        self.assertEqual(actual, "南方分公司火电机组实际上网偏差电量为-93万千瓦时，实现45万元增收。")

    def test_realtime_not_cleared_skips_spot_section(self) -> None:
        # 报告日当天的工作簿被误当 D-2：实时电量/偏差/实际偏差/收益全为 0，
        # 应判定数据未出、不生成现货偏差段落，但表1 照常填。
        from openpyxl import load_workbook

        target = Path(self._directory.name) / "出清情况（分公司2026.11.5）.xlsx"
        shutil.copy(self.workbook_path, target)
        book = load_workbook(target)
        sheet = book["分公司"]
        for column in (7, 11, 13, 14):
            sheet.cell(6, column, 0)
        book.save(target)
        book.close()

        data = load_daily_clearing_inputs("2026-11-05", target)

        self.assertIsNone(data["spot"])
        self.assertIn("实时出清数据为 0", data["spotSkipReason"])
        self.assertEqual(len(data["rows"]), 11)

    def test_table_and_spot_paragraphs_are_written_to_template(self) -> None:
        target = Path(self._directory.name) / "report.docx"
        shutil.copy(LOCAL_TEMPLATE_PATH, target)
        document = Document(target)
        self.assertEqual(fill_daily_clearing_table(document.tables[0], self.data["rows"]), 11)
        self.assertTrue(fill_spot_deviation_analysis(
            document, build_spot_deviation_texts(self.data["spot"])))
        document.save(target)

        saved = Document(target)
        table = saved.tables[0]
        company_row = next(
            row for row in table.rows
            if row.cells[0].text.replace(" ", "") == "分公司火电"
        )
        self.assertEqual(company_row.cells[19].text.strip(), "61")
        self.assertEqual(company_row.cells[21].text.strip(), "360")
        texts = [paragraph.text.strip() for paragraph in saved.paragraphs]
        self.assertIn("日前-实时：", texts)
        label = texts.index("实际-实时：")
        self.assertIn("实现45万元增收", texts[label + 1])

    def test_spot_paragraphs_are_not_red(self) -> None:
        # 现货偏差分析两段正文不标红负数，只有日清分表与市场分析段标红。
        target = Path(self._directory.name) / "report_plain.docx"
        shutil.copy(LOCAL_TEMPLATE_PATH, target)
        document = Document(target)
        fill_spot_deviation_analysis(document, build_spot_deviation_texts(self.data["spot"]))
        document.save(target)

        saved = Document(target)
        texts = [paragraph.text.strip() for paragraph in saved.paragraphs]
        for heading in ("日前-实时：", "实际-实时："):
            body = saved.paragraphs[texts.index(heading) + 1]
            reds = [
                run.text
                for run in body.runs
                if run.font.color and run.font.color.rgb
                and str(run.font.color.rgb).upper() == "FF0000"
            ]
            self.assertEqual(reds, [], f"{heading} 正文不应标红")


if __name__ == "__main__":
    unittest.main()
