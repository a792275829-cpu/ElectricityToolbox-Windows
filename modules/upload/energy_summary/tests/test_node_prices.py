"""节点电价真实结构解析、异常校验与汇总文件回读。"""
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from openpyxl import Workbook, load_workbook

TOOLBOX_TEST_TAGS = ()
ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "core"))
from shared.trade.node_prices import (
    NODE_GROUPS, NODE_TIME_SLOTS, QINGYUAN_NODE, collect_node_prices, parse_node_prices,
)
from toolbox.review_classification import prepare_review_folder
from toolbox.tasks import CancellationToken

SPEC = importlib.util.spec_from_file_location("summary_node_prices", ROOT / "modules/upload/energy_summary/summarize_511_excel.py")
summary = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = summary
SPEC.loader.exec_module(summary)


class NodePriceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        patch = mock.patch.dict(os.environ, {"TOOLBOX_DOMAIN_BACKEND": "python", "TOOLBOX_XLSX_BACKEND": "python"})
        patch.start()
        self.addCleanup(patch.stop)

    def source(self, market="日前", day="2026-11-12", bad=None, duplicate=False):
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = f"{market}节点电价查询({day})"
        # Reverse columns to prove matching follows time labels.
        sheet.append(["节点名称", "数据项", *reversed(NODE_TIME_SLOTS)])
        for name, offset in (("甲海风升压站", 0), ("乙升压站", 10), ("丙海风", 20), ("其他", 999)):
            values = [str(i + offset - 10) for i in reversed(range(96))]
            if bad is not None and name == "乙升压站":
                values[0] = bad
            sheet.append([name, "电价(元/MWh)", *values])
        if duplicate:
            sheet.append(["丙海风", "电价(元/MWh)", *([0] * 96)])
        province = workbook.create_sheet(f"全省-{market}节点电价查询({day})")
        province.append(["节点名称", "数据项", *reversed(NODE_TIME_SLOTS)])
        province.append(["全省", "电价(元/MWh)", *[i - 50.25 for i in reversed(range(96))]])
        extra = workbook.create_sheet("Sheet1")
        extra.append([999] * 96)
        path = self.folder / f"{market}节点电价查询({day}).xlsx"
        workbook.save(path)
        workbook.close()
        return path

    def assert_blank_rows(self, sheet, rows):
        for row in rows:
            for column in range(1, len(NODE_TIME_SLOTS) + 2):
                cell = sheet.cell(row, column)
                self.assertIsNone(cell.value)
                self.assertIsNone(cell.fill.fill_type)
                self.assertIsNone(cell.border.left.style)
                self.assertIsNone(cell.border.right.style)
                self.assertIsNone(cell.border.top.style)
                self.assertIsNone(cell.border.bottom.style)

    def test_identical_duplicates_count_once_in_summary(self):
        """同名节点按时点比较数值，重复行不得改变均价或全省电价。"""
        paths = [self.source(), self.source("实时", "2026-11-10")]
        workbook = load_workbook(paths[0])
        workbook.active.append(["丙海风", "电价(元/MWh)", *reversed(range(10, 106))])
        province = workbook.worksheets[1]
        province.append([cell.value for cell in province[2]])
        workbook.save(paths[0])
        workbook.close()
        originals = [p.read_bytes() for p in paths]
        prepare_review_folder(self.folder, logger=lambda _: None, token=CancellationToken(), template=self.folder / "不存在")
        unit = summary.UnitData("海门", "海门", "1号机")
        with mock.patch.object(summary, "collect_units", return_value=[unit]):
            output = summary.run_summary(self.folder, self.folder / "测试汇总.xlsx")
        workbook = load_workbook(output, data_only=True)
        try:
            self.assertEqual(workbook.sheetnames, ["海门", "日前节点电价汇总", "实时节点电价汇总"])
            dayahead = workbook["日前节点电价汇总"]
            realtime = workbook["实时节点电价汇总"]
            for sheet in (dayahead, realtime):
                self.assertEqual(sheet.freeze_panes, "B2")
                self.assertEqual(sheet["A1"].value, "元/MWh")
                self.assertEqual([cell.value for cell in sheet[1]][1:], NODE_TIME_SLOTS)
                self.assertEqual(sheet.max_row, 15)
            for sheet, row, label, expected in (
                (dayahead, 2, "全省日前", [i - 50.25 for i in range(96)]),
                (realtime, 3, "全省实时", [i - 50.25 for i in range(96)]),
                (dayahead, 8, "海风日前", list(range(96))),
                (realtime, 9, "海风实时", list(range(96))),
            ):
                self.assertEqual(sheet.cell(row, 1).value, label)
                self.assertEqual([cell.value for cell in sheet[row][1:]], expected)
                self.assertTrue(all(cell.number_format == "0.00" for cell in sheet[row][1:]))
                self.assertTrue(all(cell.fill.fill_type == "solid" for cell in sheet[row][1:]))
            self.assert_blank_rows(dayahead, (3, 5, 7, 9, 11, 13, 14))
            self.assert_blank_rows(realtime, (2, 4, 6, 8, 10, 12, 14))
            self.assertEqual(dayahead["A15"].value, "日前来源日期")
            self.assertEqual(dayahead["B15"].value, "2026-11-12")
            self.assertEqual(realtime["A15"].value, "实时来源日期")
            self.assertEqual(realtime["B15"].value, "2026-11-10")
        finally:
            workbook.close()
        self.assertEqual([p.read_bytes() for p in paths], originals)
        self.assertEqual(parse_node_prices(paths[0]).count, 3)

    def test_duplicate_sheet_still_checks_date_and_last_slot(self):
        path = self.source()
        workbook = load_workbook(path)
        sheet = workbook.create_sheet("补充(2026-11-12)")
        sheet.append(["节点名称", "数据项", *NODE_TIME_SLOTS])
        sheet.append(["丙海风", "电价(元/MWh)", *range(10, 106)])
        workbook.save(path)
        self.assertEqual(parse_node_prices(path).count, 3)
        sheet.title = "补充(2026-11-13)"
        workbook.save(path)
        with self.assertRaisesRegex(ValueError, "多个表格日期"):
            parse_node_prices(path)
        sheet.title = "补充(2026-11-12)"
        sheet.cell(2, 98).value = 105.001
        workbook.save(path)
        workbook.close()
        with self.assertRaisesRegex(ValueError, "节点重复.*电价不一致"):
            parse_node_prices(path)

    def test_nodes_only_and_missing_market(self):
        self.source()
        output = summary.run_summary(self.folder, self.folder / "测试汇总.xlsx")
        workbook = load_workbook(output, data_only=True)
        try:
            self.assertEqual(workbook.sheetnames, ["日前节点电价汇总", "实时节点电价汇总"])
            dayahead = workbook["日前节点电价汇总"]
            realtime = workbook["实时节点电价汇总"]
            self.assertEqual(dayahead["A15"].value, "日前来源日期")
            self.assertEqual(dayahead["B15"].value, "2026-11-12")
            self.assertEqual(realtime["A15"].value, "实时来源日期")
            self.assertEqual(realtime["B15"].value, "未提供")
            self.assertTrue(all(cell.value is None for cell in dayahead[4][1:]))
            for row, label in zip((3, 5, 7, 9, 11, 13), ("全省实时", "煤核实时", "气机实时", "海风实时", "光伏实时", "清远实时")):
                self.assertEqual(realtime.cell(row, 1).value, label)
                self.assertTrue(all(cell.value is None for cell in realtime[row][1:]))
                self.assertTrue(all(cell.fill.fill_type is None for cell in realtime[row][1:]))
            self.assert_blank_rows(dayahead, (3, 5, 7, 9, 11, 13, 14))
            self.assert_blank_rows(realtime, (2, 4, 6, 8, 10, 12, 14))
        finally:
            workbook.close()

    def test_builtin_summary_uses_matched_nodes_and_leaves_missing_market_blank(self):
        path = self.source()
        workbook = load_workbook(path)
        coal, other_coal = NODE_GROUPS["煤核"][:2]
        for name, value in ((coal, 10), (other_coal, 30), (f"{coal}同名测试", 900),
                            (NODE_GROUPS["气机"][0], 40), (NODE_GROUPS["光伏"][0], 50), (QINGYUAN_NODE, 60),
                            ("其他清远站220_KV#2", 800)):
            workbook.active.append([name, "电价(元/MWh)", *([value] * 96)])
        workbook.save(path)
        workbook.close()

        output = summary.run_summary(self.folder, self.folder / "测试汇总.xlsx")
        workbook = load_workbook(output, data_only=True)
        try:
            dayahead = workbook["日前节点电价汇总"]
            realtime = workbook["实时节点电价汇总"]
            self.assertEqual([cell.value for cell in dayahead[1]][1:], NODE_TIME_SLOTS)
            self.assertEqual([cell.value for cell in realtime[1]][1:], NODE_TIME_SLOTS)
            for row, label, expected in ((4, "煤核日前", 20), (6, "气机日前", 40),
                                         (10, "光伏日前", 50), (12, "清远日前", 60)):
                self.assertEqual(dayahead.cell(row, 1).value, label)
                self.assertEqual([cell.value for cell in dayahead[row][1:]], [expected] * 96)
                self.assertTrue(all(cell.number_format == "0.00" for cell in dayahead[row][1:]))
                self.assertTrue(all(cell.value is None for cell in realtime[row + 1][1:]))
            self.assert_blank_rows(dayahead, (3, 5, 7, 9, 11, 13, 14))
            self.assert_blank_rows(realtime, (2, 4, 6, 8, 10, 12, 14))
            self.assertEqual(dayahead["B15"].value, "2026-11-12")
            self.assertEqual(realtime["B15"].value, "未提供")
        finally:
            workbook.close()
        self.assertEqual(parse_node_prices(path).group_counts, {"煤核": 2, "气机": 1, "光伏": 1, "清远": 1})

    def test_invalid_price_duplicate_node_and_source_rejected(self):
        for bad in ("", "NaN", "不是数字"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "电价缺失或无效"):
                parse_node_prices(self.source(bad=bad))
        with self.assertRaisesRegex(ValueError, "节点重复"):
            parse_node_prices(self.source(duplicate=True))
        self.source()
        self.source(day="2026-11-13")
        with self.assertRaisesRegex(ValueError, "来源冲突"):
            collect_node_prices(self.folder, lambda _: None)

    def test_missing_time_and_date_mismatch_rejected(self):
        path = self.source()
        workbook = load_workbook(path)
        workbook.active["C1"] = "错误时点"
        workbook.save(path)
        workbook.close()
        with self.assertRaisesRegex(ValueError, "表头缺失或重复"):
            parse_node_prices(path)
        path = self.source()
        renamed = path.with_name("日前节点电价查询(2026-11-13).xlsx")
        path.rename(renamed)
        with self.assertRaisesRegex(ValueError, "日期不一致"):
            parse_node_prices(renamed)

    def test_province_missing_invalid_duplicate_or_wrong_date_rejected(self):
        for issue, message in (("missing", "第二个工作表"), ("invalid", "电价缺失或无效"),
                               ("duplicate", "节点重复"), ("date", "多个表格日期")):
            path = self.source()
            workbook = load_workbook(path)
            sheet = workbook.worksheets[1]
            if issue == "missing":
                sheet["A2"] = "其他"
            elif issue == "invalid":
                sheet["C2"] = None
            elif issue == "duplicate":
                sheet.append(["全省", "电价(元/MWh)", *([1] * 96)])
            else:
                sheet.title = "全省-日前节点电价查询(2026-11-13)"
            workbook.save(path)
            workbook.close()
            with self.subTest(issue=issue), self.assertRaisesRegex(ValueError, message):
                parse_node_prices(path)
