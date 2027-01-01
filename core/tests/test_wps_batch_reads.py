from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, time, timedelta
from pathlib import Path
from unittest import mock

from openpyxl import Workbook

from toolbox.runtime import load_module

TOOLBOX_TEST_TAGS = ()

class WpsBatchReadTests(unittest.TestCase):
    def test_native_decodes_shared_strings_implicit_rows_and_formula_cache(self):
        from zipfile import ZipFile
        from openpyxl.utils.datetime import MAC_EPOCH
        from shared.native.excel import call, native_binary

        binary = native_binary()
        if binary is None or not call(binary, "capabilities", "").get("wps_ranges_decoded"):
            self.skipTest("未构建支持 WPS 直接解码的原生程序")
        root = Path(__file__).resolve().parents[2]
        module = load_module("wps_direct_values_test", root / "modules/upload/wps_writer" / "wps_operations.py")
        with tempfile.TemporaryDirectory() as directory:
            base, path = Path(directory) / "base.xlsx", Path(directory) / "source.xlsx"
            workbook = Workbook()
            workbook.epoch = MAC_EPOCH
            workbook.active.title = "数据"
            workbook.active["A1"] = datetime(1904, 1, 2, 8, 30)
            workbook.active["F1"] = 0.1
            workbook.active["F1"].number_format = '0.000 "[h]"'
            workbook.save(base)
            workbook.close()
            ns = module._WORKSHEET_NS
            xml = (f'<worksheet xmlns="{ns}" xmlns:x="{ns}"><sheetData>'
                   '<x:row><c r="A1" s="1"><v>1.354166666666667</v></c>'
                   '<c t="s"><v>0</v></c><c r="C1" t="str"><f>""</f><v/></c>'
                   '<c r="D1"/><c r="E1"><v>9007199254740993</v></c>'
                   '<c r="F1" s="2"><v>0.12345678901234567</v></c></x:row>'
                   '<x:row><c r="A2"><f>1+2</f><v>3</v></c>'
                   '<c r="B2"><f>1+3</f><v/></c></x:row></sheetData></worksheet>')
            with ZipFile(base) as source, ZipFile(path, "w") as modified:
                for name in source.namelist():
                    data = source.read(name)
                    if name == "[Content_Types].xml":
                        data = data.replace(b'</Types>', b'<Override PartName="/xl/sharedStrings.xml" '
                            b'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/></Types>')
                    modified.writestr(name, xml if name == "xl/worksheets/sheet1.xml" else data)
                modified.writestr("xl/sharedStrings.xml", f'<sst xmlns="{ns}"><si><r><t>汉 &amp; </t></r>'
                                  '<rPh sb="0" eb="1"><t>han</t></rPh><r><t>&lt;字&gt;</t></r></si></sst>')
            requests = [("数据", "A1:F1"), ("数据", "A2:A2")]
            with mock.patch.dict("os.environ", TOOLBOX_XLSX_BACKEND="python"):
                expected = module.read_excel_ranges(path, requests)
            with mock.patch.dict("os.environ", TOOLBOX_XLSX_BACKEND="rust"), mock.patch.object(
                module, "load_excel_workbook", side_effect=AssertionError("opened full workbook")
            ):
                self.assertEqual(module.read_excel_ranges(path, requests), expected)
                with self.assertRaisesRegex(ValueError, "数据!B2"):
                    module.read_excel_ranges(path, [("数据", "B2:B2")])
            self.assertEqual(expected[0][0][0], ["1904-01-02 08:30:00", "汉 & <字>", "", "",
                                                 9007199254740993, 0.12345678901234567])
            result = call(binary, "wps_ranges", path, payload=dict(date_1904=True,
                shared_strings="xl/sharedStrings.xml", sheets=[dict(member="xl/worksheets/sheet1.xml", ranges=[[3, 1, 4, 1]])]))
            self.assertEqual(result["sheets"][0]["cells"], [[1, 3, ""], [1, 4, None]])

    def test_native_regions_keep_types_gaps_and_overlap(self) -> None:
        from shared.native.excel import call, native_binary

        binary = native_binary()
        if binary is None or not call(binary, "capabilities", "").get("wps_ranges_decoded"):
            self.skipTest("未构建支持 WPS 直接解码的原生程序")
        root = Path(__file__).resolve().parents[2]
        module = load_module("wps_native_regions_test", root / "modules/upload/wps_writer" / "wps_operations.py")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "带空行的表.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "数据"
            sheet.append(["甲<&>乙", datetime(2026, 11, 26, 8, 30), True])
            sheet["A4"] = time(23, 15)
            sheet["B4"] = timedelta(hours=28)
            sheet["C4"] = 0.125
            sheet["C4"].number_format = "0.0%"
            sheet.merge_cells("A6:B6")
            sheet["A6"] = "合并"
            workbook.save(path)
            workbook.close()
            before = path.read_bytes()
            requests = [("数据", "A1:C4"), ("数据", "B4:C7"), ("数据", "A5:B6"),
                        ("数据", "A8:B9")]
            with mock.patch.dict("os.environ", TOOLBOX_XLSX_BACKEND="python"):
                expected = module.read_excel_ranges(path, requests)
            with mock.patch.dict("os.environ", TOOLBOX_XLSX_BACKEND="auto"), mock.patch.object(
                module, "_read_native_regions", side_effect=AssertionError("small sheet started Rust")
            ):
                self.assertEqual(module.read_excel_ranges(path, requests), expected)
            with mock.patch.dict("os.environ", TOOLBOX_XLSX_BACKEND="rust"), mock.patch.object(
                module, "validate_formula_caches", side_effect=AssertionError("native read fell back")
            ):
                actual = module.read_excel_ranges(path, requests)
            self.assertEqual(actual, expected)
            self.assertEqual(actual[0][0][0], ["甲<&>乙", "2026-11-26 08:30:00", True])
            self.assertEqual(actual[0][0][3], ["23:15:00", timedelta(hours=28), 0.125])
            self.assertEqual(actual[3], ([], 2, 2))
            self.assertEqual(path.read_bytes(), before)

    def test_old_qingyuan_summary_cleans_only_numeric_rounding_tails(self) -> None:
        root = Path(__file__).resolve().parents[2]
        module = load_module("wps_batch_read_test", root / "modules/upload/wps_writer" / "wps_operations.py")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "上网电量汇总_2026-11-17(1).xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "汇总"
            sheet["A12"] = "清远 实际上网电量（万千瓦时）"
            sheet["B13"] = "3、4号机"
            for row, value in enumerate([84.60000000000001, 83.69999999999999, 84.67, None, "83.69999999999999"], 14):
                sheet.cell(row, 2, value)
            sheet["B38"] = 84.60000000000001
            workbook.save(path)
            workbook.close()
            first, outside = module.read_excel_ranges(path, [("汇总", "B14:B18"), ("汇总", "B38:B38")])
            self.assertEqual(first, ([[84.6], [83.7], [84.67], [""], ["83.69999999999999"]], 5, 1))
            self.assertEqual(outside, ([[84.60000000000001]], 1, 1))

    def test_multiple_ranges_use_one_open_and_keep_values_in_mapping_order(self) -> None:
        root = Path(__file__).resolve().parents[2]
        module = load_module(
            "wps_batch_read_test", root / "modules/upload/wps_writer" / "wps_operations.py"
        )
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.xlsx"
            workbook = Workbook()
            first = workbook.active
            first.title = "数据"
            first["A2"] = datetime(2026, 9, 24, 8, 30)
            first["B2"] = 0.125
            first["A5"] = 7
            second = workbook.create_sheet("补充")
            second["C3"] = "完成"
            workbook.save(source)
            workbook.close()

            def mapping(sheet: str, start: str, end: str, target: str):
                return module.MappingRow(
                    kdocs_url="https://example.invalid/table",
                    local_file=str(source),
                    source_sheet=sheet,
                    source_start=start,
                    source_end=end,
                    target_sheet="目标",
                    target_start=target,
                    target_end=target if start == end else "B" + target[1:],
                )

            mappings = [
                mapping("数据", "A2", "B2", "A10"),
                mapping("补充", "C3", "C3", "A20"),
                mapping("数据", "A5", "B5", "A30"),
            ]
            with mock.patch.dict("os.environ", TOOLBOX_XLSX_BACKEND="python"), mock.patch.object(
                module, "load_excel_workbook", wraps=module.load_excel_workbook
            ) as opened:
                prepared = module.prepare_mappings(mappings)

            self.assertEqual(1, opened.call_count)
            self.assertEqual([1, 2, 3], [item.index for item in prepared])
            self.assertEqual([["2026-09-24 08:30:00", 0.125]], prepared[0].values)
            self.assertEqual([["完成"]], prepared[1].values)
            self.assertEqual([[7, ""]], prepared[2].values)
            self.assertEqual([1, 1, 1], [item.rows for item in prepared])

    def test_online_and_excel_sources_keep_original_mapping_order(self) -> None:
        root = Path(__file__).resolve().parents[2]
        module = load_module(
            "wps_mixed_source_read_test", root / "modules/upload/wps_writer" / "wps_operations.py"
        )
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.xlsx"
            workbook = Workbook()
            workbook.active.title = "数据"
            workbook.active["A1"] = 42
            workbook.save(source)
            workbook.close()
            mappings = [
                module.MappingRow(
                    "https://example.invalid/target", str(source), "数据", "A1", "A1", "目标", "A1", "A1"
                ),
                module.MappingRow(
                    "https://example.invalid/target", "", "在线", "B2", "B2", "目标", "A2", "A2",
                    source_type="kdocs", source_url="https://example.invalid/source",
                ),
                module.MappingRow(
                    "https://example.invalid/target", str(source), "数据", "A1", "A1", "目标", "A3", "A3"
                ),
            ]
            with mock.patch.object(module, "read_online_ranges", return_value=[[["在线值"]]]) as online:
                prepared = module.prepare_mappings(mappings)

            self.assertEqual([[[42]], [["在线值"]], [[42]]], [item.values for item in prepared])
            online.assert_called_once()

    def test_online_regions_share_context_and_preserve_order(self) -> None:
        root = Path(__file__).resolve().parents[2]
        module = load_module("wps_online_batch_test", root / "modules/upload/wps_writer/wps_operations.py")
        requests = [
            ("https://example.invalid/a", "数据", "B2", 1, 1),
            ("https://example.invalid/b", "补充", "A1:B1", 1, 2),
            ("https://example.invalid/a", "数据", "C3", 1, 1),
        ]
        context = mock.Mock()
        with mock.patch.object(module, "sync_playwright"), \
             mock.patch.object(module, "open_browser_context", return_value=(None, context, True)) as opened, \
             mock.patch.object(module, "find_or_open_page") as find, \
             mock.patch.object(module, "evaluate_wps_operation", side_effect=[None, [0.125, "完成"], 42]):
            result = module.read_online_ranges(requests, "persistent", "", lambda _: None)
        self.assertEqual(result, [[[""]], [[0.125, "完成"]], [[42]]])
        opened.assert_called_once()
        self.assertEqual(find.call_args_list, [mock.call(context, request[0]) for request in requests])
        context.close.assert_called_once()

    def test_online_failure_closes_owned_context_and_stops_remaining_reads(self) -> None:
        root = Path(__file__).resolve().parents[2]
        module = load_module("wps_online_failure_test", root / "modules/upload/wps_writer/wps_operations.py")
        requests = [("https://example.invalid/a", "数据", "A1", 1, 1)] * 3
        for owned in (False, True):
            with self.subTest(owned=owned):
                context = mock.Mock()
                with mock.patch.object(module, "sync_playwright"), \
                     mock.patch.object(module, "open_browser_context", return_value=(None, context, owned)), \
                     mock.patch.object(module, "find_or_open_page"), \
                     mock.patch.object(module, "evaluate_wps_operation", side_effect=[42, RuntimeError("source failed")]) as evaluate:
                    with self.assertRaisesRegex(RuntimeError, "source failed"):
                        module.read_online_ranges(requests, "cdp", "", lambda _: None)
                self.assertEqual(evaluate.call_count, 2)
                self.assertEqual(context.close.call_count, int(owned))

    def test_node_price_sheet_compatibility_across_layouts(self) -> None:
        root = Path(__file__).resolve().parents[2]
        module = load_module("wps_node_price_compat_test", root / "modules/upload/wps_writer/wps_operations.py")
        da_province = [100 + i for i in range(96)]
        rt_province = [200 + i for i in range(96)]
        da_coal = [300 + i for i in range(96)]
        rt_coal = [400 + i for i in range(96)]
        da_offshore = [500 + i for i in range(96)]
        rt_offshore = [600 + i for i in range(96)]

        def write_row(sheet, row: int, start_col: int, values: list[int]) -> None:
            for offset, value in enumerate(values):
                sheet.cell(row, start_col + offset, value)

        with tempfile.TemporaryDirectory() as directory:
            split_path = Path(directory) / "split.xlsx"
            wb = Workbook()
            da = wb.active
            da.title = "日前节点电价汇总"
            write_row(da, 2, 2, da_province)
            write_row(da, 4, 2, da_coal)
            write_row(da, 8, 2, da_offshore)
            rt = wb.create_sheet("实时节点电价汇总")
            write_row(rt, 3, 2, rt_province)
            write_row(rt, 5, 2, rt_coal)
            write_row(rt, 9, 2, rt_offshore)
            wb.save(split_path)
            wb.close()

            combined_path = Path(directory) / "combined.xlsx"
            wb = Workbook()
            combined = wb.active
            combined.title = "节点电价汇总"
            write_row(combined, 2, 2, da_province)
            write_row(combined, 3, 2, rt_province)
            write_row(combined, 8, 2, da_offshore)
            write_row(combined, 9, 2, rt_offshore)
            wb.save(combined_path)
            wb.close()

            legacy_path = Path(directory) / "legacy.xlsx"
            wb = Workbook()
            province = wb.active
            province.title = "全省汇总"
            write_row(province, 2, 1, da_province)
            write_row(province, 4, 1, rt_province)
            offshore = wb.create_sheet("海风汇总")
            write_row(offshore, 2, 1, da_offshore)
            write_row(offshore, 4, 1, rt_offshore)
            wb.save(legacy_path)
            wb.close()

            split_requests = [
                ("日前节点电价汇总", "B2:CS2"),
                ("实时节点电价汇总", "B3:CS3"),
                ("日前节点电价汇总", "B8:CS8"),
                ("实时节点电价汇总", "B9:CS9"),
            ]
            legacy_requests = [
                ("全省汇总", "A2:CR2"),
                ("全省汇总", "A4:CR4"),
                ("海风汇总", "A2:CR2"),
                ("海风汇总", "A4:CR4"),
            ]
            combined_requests = [
                ("节点电价汇总", "B2:CS2"),
                ("节点电价汇总", "B3:CS3"),
                ("节点电价汇总", "B4:CS4"),
                ("节点电价汇总", "B5:CS5"),
                ("节点电价汇总", "B8:CS8"),
                ("节点电价汇总", "B9:CS9"),
            ]
            expected_four = [([da_province], 1, 96), ([rt_province], 1, 96), ([da_offshore], 1, 96), ([rt_offshore], 1, 96)]
            expected_six = [
                ([da_province], 1, 96),
                ([rt_province], 1, 96),
                ([da_coal], 1, 96),
                ([rt_coal], 1, 96),
                ([da_offshore], 1, 96),
                ([rt_offshore], 1, 96),
            ]
            with mock.patch.dict("os.environ", TOOLBOX_XLSX_BACKEND="python"):
                self.assertEqual(module.read_excel_ranges(split_path, split_requests), expected_four)
                self.assertEqual(module.read_excel_ranges(split_path, legacy_requests), expected_four)
                self.assertEqual(module.read_excel_ranges(split_path, combined_requests), expected_six)
                self.assertEqual(module.read_excel_ranges(combined_path, split_requests), expected_four)
                self.assertEqual(module.read_excel_ranges(combined_path, legacy_requests), expected_four)
                self.assertEqual(module.read_excel_ranges(legacy_path, split_requests), expected_four)
                self.assertEqual(module.read_excel_ranges(legacy_path, legacy_requests), expected_four)


if __name__ == "__main__":
    unittest.main()
