import tkinter as tk
import unittest
from tkinter import ttk
from unittest.mock import Mock, patch

from toolbox.ui.theme import configure_theme
from toolbox.ui.toolbar import WorkspaceToolbar


TOOLBOX_TEST_TAGS = ("gui",)


class ToolbarBadgeTests(unittest.TestCase):
    def test_high_contrast_uses_system_colors_for_badges_and_results(self):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        root.withdraw()
        style = ttk.Style(root)
        if "winnative" not in style.theme_names():
            self.skipTest("Windows native Tk theme required")
        with patch("toolbox.ui.theme.windows_high_contrast", return_value=True):
            configure_theme(style)
        self.assertEqual(style.theme_use(), "winnative")
        self.assertEqual(style.lookup("Attention.Quiet.TButton", "foreground"), "SystemButtonText")
        self.assertEqual(style.lookup("Error.Result.TLabel", "foreground"), "SystemWindowText")

    def test_minimal_toolbar_tracks_task_account_and_menu_states(self):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        restart = Mock()
        toolbar = WorkspaceToolbar(root, tasks=Mock(), accounts=Mock(), diagnostics=Mock(),
                                   update=Mock(), restart=restart)
        toolbar.pack(fill="x")
        self.assertEqual(toolbar.task_text.get(), "任务")
        toolbar.set_task_badge(2, 1, completed=True)
        self.assertEqual(toolbar.task_button.cget("style"), "PulseAttention.Quiet.TButton")
        toolbar.after_cancel(toolbar._highlight)
        toolbar._end_highlight()
        self.assertEqual(toolbar.task_button.cget("style"), "Attention.Quiet.TButton")
        self.assertIn("运行中 2 · 需关注 1", toolbar.task_text.get())
        toolbar.set_task_badge(0, 0)
        self.assertEqual(toolbar.task_text.get(), "任务")
        self.assertEqual(toolbar.task_button.cget("style"), "Quiet.TButton")
        toolbar.set_account("valid")
        self.assertEqual(toolbar.more.cget("style"), "Verified.Quiet.TMenubutton")
        self.assertEqual(toolbar.task_button.winfo_manager(), "grid")
        self.assertEqual(toolbar.accounts_button.winfo_manager(), "")
        self.assertIn("已验证", toolbar.menu.entrycget(0, "label"))
        self.assertEqual(toolbar.menu.entrycget(1, "label"), "环境诊断")
        self.assertEqual(toolbar.menu.entrycget(3, "label"), "重启")
        toolbar.menu.invoke(3)
        restart.assert_called_once_with()
