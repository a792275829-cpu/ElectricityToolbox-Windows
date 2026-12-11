"""市场表/交易系统 覆盖与备份开关：命令构造与桌面字段契约回归。"""
from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path
from contextlib import nullcontext
from types import SimpleNamespace
from unittest import mock

from toolbox import commands, workflows
from toolbox.runtime import ToolPaths, load_module
from toolbox.service_catalog import desktop_catalog


TOOLBOX_TEST_TAGS = ()


class CoverBackupOptionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.paths = ToolPaths(Path(__file__).resolve().parents[2])

    def test_market_table_flags(self) -> None:
        base = commands.market_table(self.paths, date(2026, 11, 8), Path("m.xlsx"))
        self.assertNotIn("--no-backup", base)
        self.assertNotIn("--skip-existing", base)
        skip = commands.market_table(
            self.paths, date(2026, 11, 8), Path("m.xlsx"),
            overwrite=False, create_backup=False, dry_run=True,
        )
        self.assertIn("--skip-existing", skip)
        self.assertIn("--no-backup", skip)
        self.assertIn("--dry-run", skip)

    def test_market_table_service_plans_range_and_legacy_single_day(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workbook = Path(directory) / "市场.xlsx"
            workbook.touch()
            dates = {"start_date": "2026年11月8日", "end_date": "2026-11-10"}
            for fields, expected_end in ((dates, "2026-11-10"), ({"run_date": "2026-11-08"}, "2026-11-08")):
                with self.subTest(fields=fields):
                    values = workflows.validate(
                        self.paths, "market-table", "run", {"workbook": str(workbook), **fields},
                    )
                    [(command, _)] = workflows.plan(self.paths, "market-table", "run", values)
                    self.assertEqual(command[2:6], ["--start-date", "2026-11-08", "--end-date", expected_end])
            with self.assertRaisesRegex(ValueError, "结束日期不能早于开始日期"):
                workflows.validate(self.paths, "market-table", "run", {
                    "workbook": str(workbook), "start_date": "2026-11-10", "end_date": "2026-11-08",
                })

    def test_market_table_range_keeps_committed_days_when_later_day_fails(self) -> None:
        from openpyxl import Workbook, load_workbook

        module = load_module("market_table_range_test", self.paths.market_table_update)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "市场.xlsx"
            fixture = Workbook()
            market = fixture.active
            market.title = module.MARKET_SHEET_NAME
            cost = fixture.create_sheet(module.COST_SHEET_NAME)
            for column, label in {"B": "日前统调负荷", "V": "发电侧申报均价", "AH": "实际统调负荷",
                                  "BB": "发电侧成交电量", "BF": "发电侧结算", "BR": "用电侧结算"}.items():
                market[f"{column}1"] = label
            for column, label in {"B": "机组运行方式", "N": "单位变动成本", "AA": "在线机组数",
                                  "AB": "燃煤", "AC": "燃气", "AE": "检修容量"}.items():
                cost[f"{column}1"] = label
            for sheet in (market, cost):
                for day in range(7, 12):
                    sheet.cell(day - 5, 1, date(2026, 11, day))
            market["B2"].number_format = "0.00"
            cost["B2"] = "运行"
            cost["B4"] = "=1+1"
            fixture.save(path)
            fixture.close()

            context = mock.Mock()
            original_copy = module.copy_previous_day_unit_operation_mode

            def copy_operation(workbook, run_date, **options):
                if run_date.day == 10:
                    raise RuntimeError("工作簿写入失败")
                return original_copy(workbook, run_date, **options)

            with (
                mock.patch.object(module, "load_config", return_value=SimpleNamespace(headless=True)),
                mock.patch.object(module, "AuthStateLock", return_value=nullcontext()) as lock,
                mock.patch.object(module, "sync_playwright", return_value=nullcontext()),
                mock.patch.object(module, "launch_context", return_value=context),
                mock.patch.object(module, "ensure_login") as login,
                mock.patch.object(module, "fetch_day_ahead_load_values",
                                  side_effect=lambda _, day: [day.day + n / 10 for n in range(20)]) as fetch,
                mock.patch.object(module, "fetch_values_or_skip",
                                  side_effect=lambda label, read: read() if label.endswith("市场负荷信息-日前") else None),
                mock.patch.object(module, "copy_previous_day_unit_operation_mode", side_effect=copy_operation),
                mock.patch.object(module, "log") as log,
            ):
                original_bytes = path.read_bytes()
                module.run_update_range(path, date(2026, 11, 8), date(2026, 11, 9),
                                        headless=True, dry_run=True)
                self.assertEqual(path.read_bytes(), original_bytes)
                self.assertEqual(list(path.parent.iterdir()), [path])
                for call in (lock, login, context, fetch):
                    call.reset_mock()
                with self.assertRaisesRegex(RuntimeError, "工作簿写入失败"):
                    module.run_update_range(path, date(2026, 11, 8), date(2026, 11, 11),
                                            headless=True, create_backup=True)
                lock.assert_called_once()
                login.assert_called_once()
                context.close.assert_called_once()
                self.assertEqual([call.args[1].day for call in fetch.call_args_list], [8, 9, 10])
                log.assert_any_call("基准日期 2026-11-10 更新失败，已停止后续日期。")

            written = load_workbook(path)
            try:
                market = written[module.MARKET_SHEET_NAME]
                cost = written[module.COST_SHEET_NAME]
                self.assertEqual((market["B3"].value, market["U3"].value), (8, 9.9))
                self.assertEqual((market["B4"].value, market["B4"].number_format), (9, "0.00"))
                self.assertIsNone(market["B5"].value)
                self.assertIsNone(market["B6"].value)
                self.assertEqual((cost["B3"].value, cost["B4"].value), ("运行", "=1+1"))
                market["V1"] = "错位列"
                written.save(path)
            finally:
                written.close()
            [backup] = list(path.parent.glob("市场.备份-*.xlsx"))
            original = load_workbook(backup)
            try:
                self.assertIsNone(original[module.MARKET_SHEET_NAME]["B3"].value)
            finally:
                original.close()
            with self.assertRaisesRegex(RuntimeError, "V 列"):
                module.validate_workbook_headers(path, range(2026, 2027))

    def test_transaction_info_flags_keep_create_backup(self) -> None:
        base = commands.transaction_info(
            self.paths, Path("t.xlsx"), date(2026, 11, 8),
            start_date=None, create_backup=True,
        )
        self.assertNotIn("--skip-existing", base)
        self.assertNotIn("--no-backup", base)
        skip = commands.transaction_info(
            self.paths, Path("t.xlsx"), date(2026, 11, 8),
            start_date=None, create_backup=False, overwrite=False,
        )
        self.assertIn("--skip-existing", skip)
        self.assertIn("--no-backup", skip)

    def test_desktop_catalog_exposes_switches(self) -> None:
        catalog = {tool["id"]: tool for tool in desktop_catalog(self.paths)}
        for tool_id in ("market-table", "transaction-info"):
            keys = {f["key"] for f in catalog[tool_id]["fields"]}
            self.assertIn("overwrite", keys)
            self.assertIn("create_backup", keys)


if __name__ == "__main__":
    unittest.main()
