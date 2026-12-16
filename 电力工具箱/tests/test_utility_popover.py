"""Verify bottom-left status pill, 3-tab utility popover, and zero-topbar minimal shell."""
from __future__ import annotations

import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

from toolbox.app import PAGE_NAMES, ToolboxApp
from toolbox.ui.utility_popover import TAB_ACCOUNT, TAB_DIAGNOSTICS, TAB_TASKS


TOOLBOX_TEST_TAGS = ("gui",)


class MinimalShellAndPopoverTests(unittest.TestCase):
    def setUp(self) -> None:
        creds = patch("toolbox.ui.credentials_panel.CredentialStore.load", return_value={})
        creds.start()
        self.addCleanup(creds.stop)
        self.app = ToolboxApp(
            workspace=Path.cwd(),
            page_factories={name: (lambda parent, _p, _r: tk.Frame(parent)) for name in PAGE_NAMES},
            lazy_pages=True,
        )
        self.app.withdraw()
        self.addCleanup(self.app.destroy)

    def test_zero_topbar_zero_search_and_three_tab_popover(self) -> None:
        self.assertFalse(hasattr(self.app, "toolbar"))
        self.assertFalse(hasattr(self.app, "nav_search"))
        self.assertFalse(self.app.utility_popover.visible)
        self.assertEqual("开发模式" if self.app.status_pill._source_mode else "正常运行",
                         self.app.status_pill.text_var.get())
        self.app.status_pill.invoke()
        self.assertTrue(self.app.utility_popover.visible)
        self.assertEqual(TAB_TASKS, self.app.utility_popover.current_tab)
        self.assertFalse(self.app.task_center.has_records())
        self.assertEqual("pack", self.app.task_center._compact_empty_label.winfo_manager())
        self.app.utility_popover.select_tab(TAB_ACCOUNT)
        self.assertEqual(TAB_ACCOUNT, self.app.utility_popover.current_tab)
        self.app.utility_popover.select_tab(TAB_DIAGNOSTICS)
        self.assertEqual(TAB_DIAGNOSTICS, self.app.utility_popover.current_tab)
        self.app.utility_popover.close()
        self.assertFalse(self.app.utility_popover.visible)

    def test_status_pill_reflects_running_and_contextual_account_state(self) -> None:
        self.app.status_pill.set_task_state(2, 0)
        self.assertIn("运行中 2", self.app.status_pill.text_var.get())
        self.app.status_pill.set_task_state(0, 1)
        self.assertIn("需关注 1", self.app.status_pill.text_var.get())
        self.app.status_pill.set_task_state(0, 0)
        self.app.status_pill.set_account_state("error", relevant=False)
        self.assertNotIn("清能", self.app.status_pill.text_var.get())
        self.app.status_pill.set_account_state("error", relevant=True)
        self.assertIn("清能需登录", self.app.status_pill.text_var.get())
        self.assertEqual(TAB_ACCOUNT, self.app.status_pill.preferred_tab())

    def test_sidebar_can_collapse_and_restore_via_toggle(self) -> None:
        self.assertEqual("grid", self.app.sidebar.winfo_manager())
        self.app.toggle_sidebar()
        self.assertEqual("", self.app.sidebar.winfo_manager())
        self.app.toggle_sidebar()
        self.assertEqual("grid", self.app.sidebar.winfo_manager())
