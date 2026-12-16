import tempfile
import tkinter as tk
import unittest
import sys
from pathlib import Path
from tkinter import ttk
from unittest.mock import patch

from toolbox.page_support import confirm_submission
from toolbox.ui.form import FormCard, date_range_row, path_row, validate_rows
from toolbox.ui.theme import configure_theme


TOOLBOX_TEST_TAGS = ("gui",)


class FormRowTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows system colors")
    def test_new_styles_use_windows_high_contrast_colors(self):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        root.withdraw()
        style = ttk.Style(root)
        with (patch("toolbox.ui.theme.windows_high_contrast", return_value=True),
              patch("toolbox_choices.windows_high_contrast", return_value=True)):
            configure_theme(style)
        for tree in ("Compact.Treeview", "TaskCenter.Treeview"):
            self.assertEqual(style.lookup(tree, "foreground"), "SystemWindowText")
            self.assertEqual(style.lookup(tree, "background", ("selected",)), "SystemHighlight")
        for label in ("RiskBanner.Warning.TLabel", "RiskBanner.Info.TLabel", "Warning.Result.TLabel"):
            self.assertEqual(style.lookup(label, "background"), "SystemWindow")
            self.assertEqual(style.lookup(label, "foreground"), "SystemWindowText")

    def test_confirmation_displays_targets_and_blocks_enter(self):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        configure_theme(ttk.Style(root))
        root.update()
        root.focus_force()
        checked = []
        focus_requests = []
        focus_force = ttk.Button.focus_force

        def track_focus(widget):
            focus_requests.append(widget.cget("text"))
            focus_force(widget)

        def inspect():
            window = next(widget for widget in root.winfo_children() if isinstance(widget, tk.Toplevel))
            if root.grab_current() is not window:
                root.after(20, inspect)
                return
            body = window.winfo_children()[0]
            actions = body.winfo_children()[-1]
            back, submit = actions.winfo_children()
            focused = window.focus_get()
            # 无交互桌面（如 CI 运行器）可能拒绝给子窗口键盘焦点，此时以焦点请求为准。
            checked.append(focused is back or focused is None)
            submit.focus_force()
            submit.event_generate("<Return>")
            checked.append(bool(window.winfo_exists()))
            if window.winfo_exists():
                listing = next(child for panel in body.winfo_children() for child in panel.winfo_children()
                               if isinstance(child, ttk.Treeview))
                checked.append(listing.set("0", "name"))
                submit.event_generate("<Escape>")
                if window.winfo_exists():
                    window.destroy()

        with patch.object(ttk.Button, "focus_force", track_focus):
            root.after(100, inspect)
            accepted = confirm_submission(root, "核对写入", "确认写入", (), (Path("目录") / "示例.xlsx",),
                                          risk_level="info", summary_rows=(("写入策略", "仅补空白"),))
        self.assertFalse(accepted)
        self.assertEqual(focus_requests, ["返回修改", "确认写入"])
        self.assertEqual(checked, [True, True, "示例.xlsx"])

    def test_first_invalid_field_is_focused_and_inline_errors_clear(self):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        card = FormCard(root, text="设置")
        card.pack(fill="x")
        start = tk.StringVar(root, "")
        end = tk.StringVar(root, "2026-12-12")
        source = tk.StringVar(root, "")
        dates = date_range_row(card, row=0, start_variable=start, end_variable=end, label="日期",
                               hint="", start_optional=False)
        picker = path_row(card, row=1, label="工作簿", variable=source, command=lambda: None,
                          button_text="选择文件", entry_width=16, icon=False, required=True)
        entry = picker.form_row.fields[0]
        root.update()
        root.focus_force()
        self.assertFalse(validate_rows(dates, picker))
        root.update()
        self.assertIs(root.focus_get(), dates.start_entry)
        self.assertTrue(dates.start_entry.instate(("invalid",)))
        self.assertTrue(entry.instate(("invalid",)))
        start.set("2026-12-12")
        with tempfile.TemporaryDirectory() as directory:
            workbook = Path(directory) / "样例.xlsx"
            workbook.touch()
            source.set(str(workbook))
            self.assertTrue(validate_rows(dates, picker))
        self.assertFalse(entry.instate(("invalid",)))
        self.assertEqual(picker.form_row.message.winfo_manager(), "")
