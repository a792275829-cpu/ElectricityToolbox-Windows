"""Parity and contract tests for Round 20 P1-1 / P1-2 native migrations."""
from __future__ import annotations

from datetime import date, datetime, timedelta
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font

from toolbox.runtime import load_module

TOOLBOX_TEST_TAGS = ()

ROOT = Path(__file__).resolve().parents[2]


class NativeP1MigrationsTests(unittest.TestCase):
    def test_spot_scan_and_verify_native_matches_python(self) -> None:
        module = load_module("p1_spot_test", ROOT / "modules/collectors/spot_price/update_spot_prices.py")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "spot.xlsx"
            book = Workbook()
            da = book.active
            da.title = module.DAY_AHEAD_SHEET
            rt = book.create_sheet(module.REAL_TIME_SHEET)
            for ws in (da, rt):
                ws.append(["日期", *[str(h) for h in range(24)]])
                ws.append([date(2026, 10, 1), *[float(h + 1) for h in range(24)]])
                ws["A2"].number_format = "yyyy/mm/dd"
                for c in range(2, 26):
                    ws.cell(2, c).number_format = "0.0000"
                # Styled blank row resets inherited format to General for A4/B4
                ws["A4"].font = Font(bold=True)
                ws["B4"].font = Font(bold=True)
                ws.append([date(2026, 10, 2), *[None] * 24])
                ws["A5"].number_format = "yyyy-mm-dd"
                ws["Z5"] = "=SUM(B5:Y5)"
            book.save(path)
            book.close()

            with mock.patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="python"):
                wb = load_workbook(path, data_only=False, read_only=True)
                try:
                    py_scan = module._SheetScan(wb[module.DAY_AHEAD_SHEET], epoch=wb.epoch)
                finally:
                    wb.close()

            with mock.patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="rust"):
                native_raw = module.native_workbook.scan_spot(path, (module.DAY_AHEAD_SHEET, module.REAL_TIME_SHEET))
                self.assertIsNotNone(native_raw)
                epoch, formats, date_flags, td_flags = module.native_workbook.resolve_formats(native_raw)
                rs_scan = module._SheetScan.from_native(
                    native_raw["sheets"][module.DAY_AHEAD_SHEET],
                    title=module.DAY_AHEAD_SHEET,
                    epoch=epoch,
                    formats=formats,
                    date_flags=date_flags,
                    td_flags=td_flags,
                )

            self.assertEqual(rs_scan.dated_rows, py_scan.dated_rows)
            self.assertEqual(rs_scan.content_rows, py_scan.content_rows)
            self.assertEqual(rs_scan.parsed_by_row, py_scan.parsed_by_row)
            self.assertEqual(rs_scan.values_by_row, py_scan.values_by_row)
            self.assertEqual(rs_scan.formats_by_row, py_scan.formats_by_row)
            self.assertEqual(rs_scan.a_formats_by_row, py_scan.a_formats_by_row)
            self.assertEqual(rs_scan.last_row, py_scan.last_row)
            self.assertEqual(rs_scan.final_a_format, py_scan.final_a_format)
            self.assertEqual(rs_scan.final_formats, py_scan.final_formats)

            # End-to-end prepare + verify under strict rust backend
            target = module.TargetSpec("归湖", path, ("tenant",), ("unit",))
            prices = module.TargetPrices(
                target=target,
                tenant_name="tenant",
                unit_id="u1",
                unit_name="unit",
                day_ahead={
                    date(2026, 10, 2): tuple(100.0 + i for i in range(24)),
                    date(2026, 10, 3): tuple(200.0 + i for i in range(24)),
                },
                real_time={
                    date(2026, 10, 2): tuple(150.0 + i for i in range(24)),
                },
            )
            with mock.patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="rust"):
                prepared = module.prepare_workbook(prices, overwrite=True)
                try:
                    module.verify_workbook(prepared.temporary, prepared.expectations, prepared.date_expectations)
                    # Corrupt format and ensure native verify catches it
                    corrupt = load_workbook(prepared.temporary)
                    corrupt[module.DAY_AHEAD_SHEET]["B5"].number_format = "0.0"
                    corrupt.save(prepared.temporary)
                    corrupt.close()
                    with self.assertRaisesRegex(RuntimeError, "格式回读失败"):
                        module.verify_workbook(prepared.temporary, prepared.expectations, prepared.date_expectations)
                finally:
                    prepared.temporary.unlink(missing_ok=True)

    def test_transaction_scan_and_verify_native_matches_python(self) -> None:
        from test_transaction_info_update import TransactionInfoUpdateTests
        module = load_module("p1_tx_test", ROOT / "modules/collectors/transaction_info/update_transaction_info.py")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "tx.xlsx"
            TransactionInfoUpdateTests._build_fixture(path)
            # Add a formula cell in historical group to verify preserved_cells readback
            wb = load_workbook(path)
            wb[module.SHEET_NAME]["E2"] = "=100+200"
            wb[module.SHEET_NAME]["E2"].number_format = "0.00"
            wb.save(path)
            wb.close()

            with mock.patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="python"):
                py_groups = module._read_workbook_groups(path)
            with mock.patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="rust"):
                rs_groups = module._read_workbook_groups(path)

            self.assertEqual(list(rs_groups.keys()), list(py_groups.keys()))
            for day in py_groups:
                self.assertEqual(rs_groups[day].tail, py_groups[day].tail)
                self.assertEqual(rs_groups[day].cells, py_groups[day].cells)
                self.assertEqual(rs_groups[day].formulas, py_groups[day].formulas)
                self.assertEqual(rs_groups[day].categories, py_groups[day].categories)

            # Prepare + verify appending and patching under strict rust backend
            day_existing = next(iter(py_groups))
            day_next = day_existing + timedelta(days=1)
            pairs = (
                module.build_daily_load_pair(
                    day_existing,
                    TransactionInfoUpdateTests._payload(day_existing),
                    TransactionInfoUpdateTests._payload(day_existing - timedelta(days=3)),
                ),
                module.build_daily_load_pair(
                    day_next,
                    TransactionInfoUpdateTests._payload(day_next),
                    TransactionInfoUpdateTests._payload(day_next - timedelta(days=3)),
                ),
            )
            with mock.patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="rust"):
                prepared = module.prepare_workbook(path, pairs, overwrite=True)
                try:
                    self.assertIn("E2", prepared.preserved_cells)
                    module.verify_workbook(prepared.temporary, prepared)
                finally:
                    prepared.temporary.unlink(missing_ok=True)

    def test_market_headers_and_load_batch_native_matches_python(self) -> None:
        module = load_module("p1_market_test", ROOT / "modules/collectors/market_table/update_market_table.py")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "market.xlsx"
            book = Workbook()
            market = book.active
            market.title = "2026年市场情况"
            for key, label in {
                "B1": "日前", "V1": "日前市场", "AH1": "实际", "BB1": "实时市场",
                "BF2": "发电侧结算", "BR2": "用户侧结算", "BR3": "市场用户总用电量",
            }.items():
                market[key] = label
            market["A4"] = date(2026, 11, 1)
            cost = book.create_sheet("2026年运行方式及成本")
            for key, label in {
                "B1": "汕头", "N1": "火电成本", "AA2": "总台数",
                "AB2": "煤机台数", "AC2": "气机台数", "AE2": "检修容量",
            }.items():
                cost[key] = label
            cost["A4"] = date(2026, 11, 1)
            book.save(path)
            book.close()

            with mock.patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="rust"):
                module.validate_workbook_headers(path, range(2026, 2027))

            # Missing sheet error matches between rust and python
            with mock.patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="rust"):
                with self.assertRaisesRegex(RuntimeError, "未找到工作表：2027年市场情况"):
                    module.validate_workbook_headers(path, range(2027, 2028))

            # Batched load extraction parity
            day = date(2026, 11, 8)
            dataset = {
                "data": {
                    "dataNetLoadDTOList": [
                        {
                            "loadType": lt,
                            "actualPeriodList": [{"date": "2026-11-08", "max": 100 + i, "min": 50 + i, "avg": 75.12345, "sum": 1800.5}],
                            "forecastPeriodList": [{"date": "2026-11-08", "max": 110 + i, "min": 55 + i, "avg": 80.5, "sum": 1900.25}],
                        }
                        for i, lt in enumerate(module.ACTUAL_LOAD_TYPES)
                    ]
                }
            }
            with mock.patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="python"):
                py_actual = module.extract_actual_load_values(dataset, day)
                py_da = module.extract_day_ahead_load_values(dataset, day)
            with mock.patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="rust"):
                rs_actual = module.extract_actual_load_values(dataset, day)
                rs_da = module.extract_day_ahead_load_values(dataset, day)
            self.assertEqual(rs_actual, py_actual)
            self.assertEqual(rs_da, py_da)

            # Unpublished date raises matching RuntimeError
            with mock.patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="rust"):
                with self.assertRaisesRegex(RuntimeError, "2026-11-09 loadType=1 没有返回实际运行数据"):
                    module.extract_actual_load_values(dataset, date(2026, 11, 9))

    def test_daily_report_lazy_snapshot_and_lazy_canonical(self) -> None:
        module = load_module(
            "p1_report_test",
            ROOT / "modules/reports/daily_report/scripts/generate_red_marked_report.py",
        )
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "clearing.xlsx"
            book = Workbook()
            brief = book.active
            brief.title = "快报（日前）"
            brief["A1"] = "标题"
            brief["F7"] = 123.45
            wide = book.create_sheet("超宽无关表")
            wide.cell(1, 260, "overflow")
            book.save(path)
            book.close()

            with mock.patch.dict(os.environ, TOOLBOX_XLSX_BACKEND="rust", TOOLBOX_DOMAIN_BACKEND="rust"):
                snap = module._ClearingWorkbookSnapshot(path)
                self.assertTrue(snap._native)
                self.assertEqual(snap.sheetnames, ["快报（日前）", "超宽无关表"])
                # Unused wide sheet not loaded on init or when reading brief
                self.assertEqual(snap["快报（日前）"].cell(7, 6).value, 123.45)
                self.assertNotIn("超宽无关表", snap._sheets)
                # Accessing the wide sheet still enforces the 256-column overflow guard
                with self.assertRaisesRegex(ValueError, "超出第 256 列"):
                    _ = snap["超宽无关表"]

        # Lazy canonical Document loading when document already has current table + spot section
        if module.LOCAL_TEMPLATE_PATH.is_file():
            doc = module.Document(module.LOCAL_TEMPLATE_PATH)
            with mock.patch.object(module, "Document", side_effect=AssertionError("canonical reloaded")):
                module.ensure_qingyuan_template_content(doc, module.LOCAL_TEMPLATE_PATH)


if __name__ == "__main__":
    unittest.main()
