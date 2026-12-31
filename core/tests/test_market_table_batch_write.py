from __future__ import annotations

import tempfile
import os
import unittest
from datetime import date
from pathlib import Path
from unittest import mock
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook

from toolbox.runtime import load_module


class MarketTableBatchWriteTests(unittest.TestCase):
    def test_date_extension_keeps_untouched_formula_caches_and_full_row_style(self) -> None:
        from shared.native import excel as toolbox_native_excel

        module = load_module("market_date_extension",
            Path(__file__).resolve().parents[2] / "modules/collectors/market_table/update_market_table.py")
        day = date(2026, 12, 15)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            template = root / "template.xlsx"
            book = Workbook()
            market = book.active
            market.title = module.MARKET_SHEET_NAME
            market["A2"], market["B2"], market["AA2"] = day, "=1+2", 0.25
            market["B2"].number_format = "0.00"
            market["AA2"].number_format = "0.0%"
            market.row_dimensions[2].height = 29.5
            other = book.create_sheet("缓存检查")
            other["A1"] = "=1+2"
            book.save(template)
            book.close()

            modes = ("python", "rust") if toolbox_native_excel.native_binary() else ("python",)
            for mode in modes:
                env_patch = {"TOOLBOX_XLSX_BACKEND": mode, "TOOLBOX_DOMAIN_BACKEND": mode}
                with self.subTest(mode=mode), mock.patch.dict(os.environ, env_patch):
                    path = root / f"{mode}.xlsx"
                    with ZipFile(template) as source, ZipFile(path, "w") as target:
                        for entry in source.infolist():
                            data = source.read(entry)
                            if entry.filename in {"xl/worksheets/sheet1.xml", "xl/worksheets/sheet2.xml"}:
                                data = data.replace(b"<f>1+2</f><v></v>", b"<f>1+2</f><v>3</v>")
                            target.writestr(entry, data)

                    with module.workbook_write_session(path) as session:
                        sheet = session.get_workbook()[module.MARKET_SHEET_NAME]
                        self.assertEqual(module.find_date_row(sheet, date(2026, 12, 16), extend=True), 3)
                    with ZipFile(path) as saved_zip:
                        for sheet_xml in ("xl/worksheets/sheet1.xml", "xl/worksheets/sheet2.xml"):
                            self.assertNotIn(b"ns0:", saved_zip.read(sheet_xml))
                    saved = load_workbook(path, data_only=True)
                    formulas = load_workbook(path, read_only=True)
                    try:
                        sheet = saved[module.MARKET_SHEET_NAME]
                        self.assertEqual(sheet["B2"].value, 3)
                        self.assertEqual(formulas[module.MARKET_SHEET_NAME]["B2"].value, "=1+2")
                        self.assertEqual(saved["缓存检查"]["A1"].value, 3)
                        self.assertEqual(sheet["A3"].value.date(), date(2026, 12, 16))
                        self.assertEqual(sheet.row_dimensions[3].height, 29.5)
                        self.assertEqual((sheet["B3"].value, sheet["B3"].number_format), (None, "0.00"))
                        self.assertEqual((sheet["AA3"].value, sheet["AA3"].number_format), (None, "0.0%"))
                    finally:
                        saved.close()
                        formulas.close()

    def test_capacity_follows_header_and_preserves_gas_limit(self) -> None:
        """气量约束占用 AE 时，检修容量只能写 AF，缺失或重复表头必须停止。"""
        module = load_module("market_table_capacity",
            Path(__file__).resolve().parents[2] / "modules/collectors/market_table/update_market_table.py")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "market.xlsx"
            book = Workbook()
            market = book.active
            market.title = module.MARKET_SHEET_NAME
            for key, label in {"B1": "日前", "V1": "日前市场", "AH1": "实际", "BB1": "实时市场",
                               "BF2": "发电侧结算", "BR2": "用户侧结算", "BR3": "市场用户总用电量"}.items():
                market[key] = label
            cost = book.create_sheet(module.COST_SHEET_NAME)
            for key, label in {"B1": "汕头", "N1": "火电成本", "AA2": "总台数", "AB2": "煤机台数",
                               "AC2": "气机台数", "AE2": "气量约束上限（折上网）", "AF2": "检修\n容量"}.items():
                cost[key] = label
            day = date(2026, 12, 16)
            cost["A4"], cost["AE4"] = day, 99
            book.save(path)
            module.validate_workbook_headers(path, range(2026, 2027))
            module.write_market_board_online_unit_values(path, day, [20, 21], overwrite=True)
            saved = load_workbook(path)
            sheet = saved[module.COST_SHEET_NAME]
            self.assertEqual([sheet[key].value for key in ("AA4", "AE4", "AF4")], [20, 99, 21])
            saved.close()
            for label in ("检修容量", None):
                cost["AE2"] = cost["AF2"] = label
                book.save(path)
                with self.assertRaisesRegex(RuntimeError, "检修容量"):
                    module.validate_workbook_headers(path, range(2026, 2027))
            book.close()

    def test_missing_previous_market_sheet_stops_before_login(self) -> None:
        module = load_module("market_table_previous_year_preflight",
            Path(__file__).resolve().parents[2] / "modules/collectors/market_table/update_market_table.py")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "market.xlsx"
            book = Workbook()
            book.active.title = "2027年市场情况"
            book.save(path)
            book.close()
            before = path.read_bytes()
            with mock.patch.object(module, "load_config") as configure:
                with self.assertRaisesRegex(RuntimeError, "未找到工作表：2026年市场情况"):
                    module.run_update_range(path, date(2027, 1, 6), date(2027, 1, 6), headless=True)
                configure.assert_not_called()
            self.assertEqual(before, path.read_bytes())

    def test_year_boundary_writes_to_matching_sheets_and_reads_previous_year(self) -> None:
        module = load_module("market_table_year_boundary",
            Path(__file__).resolve().parents[2] / "modules/collectors/market_table/update_market_table.py")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "market.xlsx"
            book = Workbook()
            previous = book.active
            previous.title = "2026年运行方式及成本"
            previous["A2"] = date(2026, 12, 31)
            previous["B2"] = 0.25
            previous["B2"].number_format = "0.00%"
            market = book.create_sheet("2027年市场情况")
            cost = book.create_sheet("2027年运行方式及成本")
            cost["AE1"] = "检修容量"
            for sheet in (market, cost):
                sheet["A2"] = date(2027, 1, 1)
            book.save(path)
            book.close()
            day = date(2027, 1, 1)
            with module.workbook_write_session(path):
                module.write_market_row_values(path, day, [3, 4], start_column="B", expected_count=2, label="测试")
                module.write_unit_cost_price_values(path, day, list(range(11)))
                module.write_market_board_online_unit_values(path, day, [20, 21])
                module.write_spot_clearing_unit_count_values(path, day, [22, 23])
                module.copy_previous_day_unit_operation_mode(path, day)
            written = load_workbook(path)
            try:
                market = written["2027年市场情况"]
                cost = written["2027年运行方式及成本"]
                self.assertEqual([market["B2"].value, market["C2"].value], [3, 4])
                self.assertEqual([cost["N2"].value, cost["X2"].value], [0, 10])
                self.assertEqual([cost[key].value for key in ("AA2", "AB2", "AC2", "AE2")], [20, 22, 23, 21])
                self.assertEqual((cost["B2"].value, cost["B2"].number_format), (0.25, "0.00%"))
                self.assertEqual(written["2026年运行方式及成本"]["B2"].value, 0.25)
            finally:
                written.close()
            with self.assertRaisesRegex(RuntimeError, "2028年运行方式及成本.*实际工作表.*2027年市场情况"):
                module.write_unit_cost_price_values(path, date(2028, 1, 1), list(range(11)))

    def test_external_save_during_session_is_preserved(self) -> None:
        module = load_module("market_table_external_save_test",
            Path(__file__).resolve().parents[2] / "modules/collectors/market_table/update_market_table.py")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "market.xlsx"
            book = Workbook()
            book.active["A1"] = "原值"
            book.save(path)
            book.close()
            session = module.WorkbookWriteSession(path)
            updated = session.get_workbook()
            updated.active["B1"] = 42
            session.record(updated.active["B1"])
            external = load_workbook(path)
            external.active["A1"] = "外部保存"
            external.save(path)
            external.close()
            original = path.read_bytes()
            try:
                with self.assertRaisesRegex(RuntimeError, "工作簿被修改"):
                    session.commit()
            finally:
                updated.close()
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(Path(directory).iterdir()), [path])

    def test_readback_format_mismatch_preserves_original(self) -> None:
        module = load_module(
            "market_table_stream_verification_test",
            Path(__file__).resolve().parents[2] / "modules/collectors/market_table/update_market_table.py",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "market.xlsx"
            workbook = Workbook()
            workbook.active.title = module.MARKET_SHEET_NAME
            workbook.active["V2"] = 0.125
            workbook.active["V2"].number_format = "0.00%"
            workbook.save(path)
            original = path.read_bytes()
            session = module.WorkbookWriteSession(path)
            updated = session.get_workbook()
            updated[module.MARKET_SHEET_NAME]["V2"] = 0.25
            session.record(updated[module.MARKET_SHEET_NAME]["V2"])
            save = updated.save

            def corrupt_format(target):
                save(target)
                changed = load_workbook(target)
                changed[module.MARKET_SHEET_NAME]["V2"].number_format = "0.000"
                changed.save(target)
                changed.close()

            try:
                with mock.patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="python"), mock.patch.object(updated, "save", side_effect=corrupt_format):
                    with self.assertRaisesRegex(RuntimeError, "市场表保存后回读不一致"):
                        session.commit()
            finally:
                updated.close()
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(path.parent.glob(".market.*.xlsx")), [])

    def test_numeric_write_ignores_date_format_on_previous_blank_row(self) -> None:
        module = load_module(
            "market_table_numeric_format_test",
            Path(__file__).resolve().parents[2] / "modules/collectors/market_table" / "update_market_table.py",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "market.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = module.COST_SHEET_NAME
            sheet["A2"] = date(2026, 9, 23)
            sheet["AE1"] = "检修容量"
            sheet["A3"] = date(2026, 9, 24)
            sheet["AA2"].number_format = "[$-409]yyyy/mm/dd;@"
            sheet["AA3"].number_format = "0_ "
            workbook.save(path)

            with module.workbook_write_session(path):
                module.write_market_board_online_unit_values(
                    path, date(2026, 9, 24), [504, 9000]
                )

            saved = load_workbook(path)
            try:
                self.assertEqual(saved[module.COST_SHEET_NAME]["AA3"].value, 504)
                self.assertEqual(saved[module.COST_SHEET_NAME]["AA3"].number_format, "0_ ")
            finally:
                saved.close()

    def test_failed_update_keeps_original_workbook(self) -> None:
        module = load_module(
            "market_table_batch_failure_test",
            Path(__file__).resolve().parents[2] / "modules/collectors/market_table" / "update_market_table.py",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "market.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = module.MARKET_SHEET_NAME
            sheet["A2"] = date(2026, 7, 2)
            workbook.save(path)
            original_bytes = path.read_bytes()

            with self.assertRaisesRegex(RuntimeError, "模拟后续接口失败"):
                with module.workbook_write_session(path):
                    module.write_day_ahead_market_values(
                        path, date(2026, 7, 2), list(range(12))
                    )
                    raise RuntimeError("模拟后续接口失败")

            self.assertEqual(path.read_bytes(), original_bytes)

    def test_one_workbook_load_and_save_preserves_values_and_formats(self) -> None:
        module = load_module(
            "market_table_batch_write_test",
            Path(__file__).resolve().parents[2] / "modules/collectors/market_table" / "update_market_table.py",
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "market.xlsx"
            workbook = Workbook()
            market = workbook.active
            market.title = module.MARKET_SHEET_NAME
            cost = workbook.create_sheet(module.COST_SHEET_NAME)
            for sheet in (market, cost):
                sheet["A2"] = date(2026, 7, 1)
                sheet["A3"] = date(2026, 7, 2)
            market["V2"].number_format = "0.00%"
            cost["N2"].number_format = "0.00"
            cost["B2"] = "运行"
            cost["B3"] = "已有"
            workbook.save(path)

            original_load = module.load_workbook_checked
            original_loads = []

            def counted_load(workbook_path, **kwargs):
                if Path(workbook_path).resolve() == path.resolve():
                    original_loads.append(kwargs)
                return original_load(workbook_path, **kwargs)

            with mock.patch.object(module, "load_workbook_checked", side_effect=counted_load):
                with module.workbook_write_session(path):
                    market_summary = module.write_day_ahead_market_values(
                        path, date(2026, 7, 2), list(range(12))
                    )
                    cost_summary = module.write_unit_cost_price_values(
                        path, date(2026, 7, 2), list(range(11))
                    )
                    operation_summary = module.copy_previous_day_unit_operation_mode(
                        path, date(2026, 7, 2)
                    )

            self.assertEqual(len(original_loads), 1)
            self.assertEqual(market_summary["range"], "V3:AG3")
            self.assertEqual(cost_summary["range"], "N3:X3")
            self.assertEqual(operation_summary["skipped"], 1)
            saved = load_workbook(path, data_only=False)
            try:
                self.assertEqual(saved[module.MARKET_SHEET_NAME]["V3"].value, 0)
                self.assertEqual(saved[module.MARKET_SHEET_NAME]["V3"].number_format, "0.00%")
                self.assertEqual(saved[module.COST_SHEET_NAME]["N3"].value, 0)
                self.assertEqual(saved[module.COST_SHEET_NAME]["N3"].number_format, "0.00")
                self.assertEqual(saved[module.COST_SHEET_NAME]["B3"].value, "已有")
                self.assertEqual(saved[module.COST_SHEET_NAME]["C3"].value, None)
            finally:
                saved.close()


if __name__ == "__main__":
    unittest.main()
