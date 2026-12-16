"""Verify PathChip, ConfigSummaryRow, and contextual FileListCard behaviors."""
from __future__ import annotations

import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from tkinter import ttk
from unittest.mock import Mock, patch

from toolbox.ui.collapsible_summary import ConfigSummaryRow
from toolbox.ui.file_list import FileListCard
from toolbox.ui.form import FormCard, path_chip_row, validate_rows
from toolbox.ui.theme import configure_theme


TOOLBOX_TEST_TAGS = ("gui",)


class PathChipAndMinimalFormTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        configure_theme(ttk.Style(self.root))

    def test_path_chip_shows_filename_status_and_opens_folder(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "2026现货价格分析-归湖.xlsx"
            target.touch()
            var = tk.StringVar(self.root, "")
            pick = Mock()
            card = FormCard(self.root)
            card.pack(fill="x")
            chip = path_chip_row(card, row=0, label="工作簿", variable=var, command=pick, required=True)
            self.assertEqual("○", chip.status_label.cget("text"))
            self.assertEqual("", chip.folder_button.winfo_manager())
            var.set(str(target))
            self.assertEqual("✓", chip.status_label.cget("text"))
            self.assertEqual(target.name, chip.name_var.get())
            self.assertEqual("grid", chip.folder_button.winfo_manager())
            chip.invoke()
            pick.assert_called_once_with()
            with patch("toolbox.ui.path_chip.open_path") as opener:
                chip.open_folder()
                opener.assert_called_once_with(target.parent)

    def test_config_summary_row_auto_expands_on_validation_error(self) -> None:
        var = tk.StringVar(self.root, "")
        summary = ConfigSummaryRow(self.root, summary_fn=lambda: "低频配置摘要", expanded=False)
        summary.pack(fill="x")
        chip = path_chip_row(summary.content, row=0, label="数据总表", variable=var,
                             command=lambda: None, required=True)
        self.assertFalse(summary.expanded)
        self.assertFalse(validate_rows(chip))
        self.assertTrue(summary.expanded)

    def test_file_list_hides_headers_when_empty_and_reveals_remove_on_select(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            sample = Path(folder) / "sample.xlsx"
            sample.write_text("x", encoding="utf-8")
            add = Mock()
            changed = Mock()
            card = FileListCard(self.root, add=add, changed=changed, empty_prompt="添加示例文件")
            card.pack(fill="x")
            self.assertEqual("grid", card.empty_zone.winfo_manager())
            self.assertEqual("", card._panel.winfo_manager())
            self.assertEqual("", card.remove_button.winfo_manager())
            card.set_paths([sample])
            self.assertEqual("", card.empty_zone.winfo_manager())
            self.assertEqual("grid", card._panel.winfo_manager())
            self.assertEqual("", card.remove_button.winfo_manager())
            card.table.selection_set("0")
            card._sync_buttons()
            self.assertEqual("pack", card.remove_button.winfo_manager())
            self.assertIn("1", card.remove_button.cget("text"))
