"""Workbook pages share navigation order, input locking, and preview semantics."""
from __future__ import annotations

import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

from toolbox.pages import (
    MarketTableUpdatePage, PowerBenefitUpdatePage, SpotPriceUpdatePage, TransactionInfoUpdatePage,
)
from toolbox.runtime import TaskRegistry, ToolPaths

TOOLBOX_TEST_TAGS = ("gui",)


class WorkbookUpdateTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.paths = ToolPaths(Path(__file__).resolve().parents[2])

    def page(self, kind):
        page = kind(self.root, self.paths, TaskRegistry())
        self.addCleanup(page.destroy)
        return page

    def test_same_reading_order_and_only_real_preview_actions(self):
        for kind, preview in ((MarketTableUpdatePage, True), (PowerBenefitUpdatePage, True),
                              (SpotPriceUpdatePage, False), (TransactionInfoUpdatePage, False)):
            with self.subTest(kind=kind):
                page = self.page(kind)
                actions = page.actions.pack_slaves()
                expected = ["预览更新", "开始更新"] if preview else ["开始更新"]
                self.assertEqual(expected, [item.cget("text") for item in actions])
                self.assertEqual([page.update_button], [b for b in actions if b.cget("style") == "Primary.TButton"])
                self.assertGreater(int(page.actions.grid_info()["row"]), int(page.content.grid_info()["row"]))
                self.assertIs(page.dates.start_variable, page.start_date)
                self.assertIs(page.dates.end_variable, page.end_date)
                self.assertEqual(kind in (PowerBenefitUpdatePage, TransactionInfoUpdatePage), page.dates.start_optional)
                self.assertEqual(kind is MarketTableUpdatePage, page.create_backup.get())
                self.assertTrue(page.overwrite.get())

    def test_task_locks_dates_paths_and_write_options_until_finish(self):
        for kind in (MarketTableUpdatePage, SpotPriceUpdatePage, TransactionInfoUpdatePage, PowerBenefitUpdatePage):
            with self.subTest(kind=kind):
                page = self.page(kind)
                if hasattr(page, "station_checkbuttons"):
                    page.station_checkbuttons[0].invoke()
                pickers = page.station_file_buttons if hasattr(page, "station_file_buttons") else (page.workbook_button,)
                inputs = [page.dates.start_entry, page.dates.end_entry, page.backup_check, page.overwrite_check,
                          page.update_button, *(widget for picker in pickers for widget in (*picker.form_row.fields, picker))]
                if page.preview_button:
                    inputs.append(page.preview_button)
                if hasattr(page, "station_checkbuttons"):
                    inputs.extend(page.station_checkbuttons)
                unselected = {widget for picker in pickers[1:] for widget in (*picker.form_row.fields, picker)}
                if hasattr(page, "station_checkbuttons"):
                    self.assertTrue(pickers[0].form_row.body.winfo_manager())
                    for hidden in pickers[1:]:
                        self.assertEqual("", hidden.form_row.body.winfo_manager())
                for running in (True, False):
                    page.set_busy(running)
                    for widget in inputs:
                        self.assertEqual(running or widget in unselected, widget.instate(["disabled"]), str(widget))

    def test_station_actions_and_risk_hint_follow_the_selection(self):
        for kind in (SpotPriceUpdatePage, PowerBenefitUpdatePage):
            with self.subTest(kind=kind):
                page = self.page(kind)
                buttons = page.actions.pack_slaves()
                self.assertTrue(all(button.instate(["disabled"]) for button in buttons))
                self.assertIn("勾选", page.selection_hint.cget("text"))
                page.station_checkbuttons[2].invoke()
                self.assertIn("海风", page.selection_hint.cget("text"))
                if kind is PowerBenefitUpdatePage:
                    page.overwrite.set(False)
                    self.assertIn("含公式", page.selection_hint.cget("text"))
                    self.assertFalse(page.dates.start_optional)
                self.assertFalse(any(button.instate(["disabled"]) for button in buttons))
                page.station_checkbuttons[2].invoke()
                page.set_busy(False)
                self.assertTrue(all(button.instate(["disabled"]) for button in buttons))

    def test_preview_goes_to_dry_run_and_write_can_be_declined(self):
        with tempfile.TemporaryDirectory() as folder:
            workbook = Path(folder) / "归湖.xlsx"
            workbook.touch()
            for kind in (MarketTableUpdatePage, PowerBenefitUpdatePage):
                with self.subTest(kind=kind):
                    page = self.page(kind)
                    if kind is MarketTableUpdatePage:
                        page.workbook.set(str(workbook))
                    else:
                        page.workbooks[0].set(str(workbook))
                        page.station_checkbuttons[0].invoke()
                    with patch.object(page, "run_process") as run, \
                            patch.object(page, "confirm_submission", return_value=False) as confirm:
                        page.preview_button.invoke()
                        confirm.assert_not_called()
                        self.assertEqual("preview", run.call_args.kwargs["action"])
                        self.assertIn("--dry-run", run.call_args.args[0])
                        page.update_button.invoke()
                        confirm.assert_called_once()
                        self.assertIn(workbook, tuple(Path(value) for value in confirm.call_args.args[3]))
                        run.assert_called_once()

    def test_workbook_preview_reads_counts_and_invalidates_on_parameter_change(self):
        page = self.page(MarketTableUpdatePage)
        page.log_console.append("基准日期 2026-12-12 预览完成，预计写入 24 格，跳过 3 格。")
        page.show_workbook_preview((Path("市场表.xlsx"),), "2026-12-12", page._preview_revision)
        table = page.preview_card.table
        self.assertEqual(("市场表.xlsx", "2026-12-12", "拟写入 24 格 · 跳过 3 格"),
                         tuple(table.item(table.get_children()[0], "values")))
        page.overwrite.set(not page.overwrite.get())
        self.assertFalse(table.get_children())
        self.assertEqual("参数已变更，请重新预览", page.preview_card.summary.cget("text"))
