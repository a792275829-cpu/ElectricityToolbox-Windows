from pathlib import Path
import tkinter as tk
from tkinter import ttk
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from toolbox_task_output import TaskOutput
from toolbox.pages import ReportPage
from toolbox.runtime import TaskRegistry
from toolbox.tasks import TaskSnapshot, TaskState
from toolbox.widgets import ToolPage


TOOLBOX_TEST_TAGS = ("gui",)


class ResultBannerTests(unittest.TestCase):
    def make_page(self):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        root.withdraw()
        surface = ttk.Frame(root)
        surface.fixed_actions_parent = ttk.Frame(root)
        canvas = Mock()
        canvas.yview.return_value = (0.0, 1.0)
        canvas.winfo_width.return_value = 700
        root.page_viewport = SimpleNamespace(canvas=canvas, refresh=Mock(), reveal=Mock())
        return ToolPage(surface, registry=TaskRegistry(), title="测试")

    def test_primary_is_selected_by_role_and_duplicate_folder_is_removed(self):
        page = self.make_page()
        folder = Path("输出")
        word, excel = folder / "报告.docx", folder / "数据.xlsx"
        page._output_directory = lambda: folder
        ReportPage._show_report_results(page, TaskOutput(outputs=(excel, word)))
        self.assertEqual(page.result_single.cget("text"), "打开 Word")
        self.assertEqual(page.result_menu.index("end"), 0)
        with patch.object(page, "_open_result_path") as opened:
            page.result_single.invoke()
            opened.assert_called_once_with(word)
            page.result_menu.invoke("打开 Excel")
            opened.assert_called_with(excel)
        page.show_results("完成", [excel])
        self.assertFalse(page.result_open.winfo_manager())
        page.show_results("完成", [excel, folder / "其他.xlsx"])
        self.assertFalse(page.result_single.winfo_manager())
        self.assertEqual(page.result_open.cget("text"), "打开结果")
        page.show_results("完成", [folder / "子目录" / "报告.pdf"])
        self.assertEqual(page.result_menu.entrycget(0, "label"), "打开所在文件夹")

    def test_auto_log_respects_manual_changes_until_next_run(self):
        page = self.make_page()
        for manual, warning, visible in ((0, False, False), (0, True, True), (2, False, True), (1, True, False)):
            page.clear_log()
            page.set_busy(True, "运行中")
            self.assertTrue(page.log_console.winfo_manager())
            for _ in range(manual):
                page.toggle_log()
            page._finish_snapshot(TaskSnapshot("fixture", "任务", TaskState.SUCCEEDED,
                                               warnings=("提示",) if warning else ()), None)
            self.assertEqual(bool(page.log_console.winfo_manager()), visible)

    def test_retry_keeps_current_command_and_resets_on_edit(self):
        page = self.make_page()
        page.tool_id = "report"
        page.report_date = tk.StringVar(page, "2026-01-01")
        command = Mock()
        button = ttk.Button(page.actions, text="开始生成", command=command)
        page.place_page_actions(button)
        original = button.cget("text")
        page._show_failure_result("执行失败", "异常")
        self.assertIn("重新生成", button.cget("text"))
        button.invoke()
        command.assert_called_once_with()
        page.report_date.set("2026-01-02")
        self.assertEqual(button.cget("text"), original)
        page._show_failure_result("待核实", "请核对")
        self.assertEqual(button.cget("text"), original)
        page._task_action = "login"
        page._show_failure_result("执行失败", "登录失败")
        self.assertEqual(button.cget("text"), original)

    def test_completion_warning_and_failure_are_distinct(self):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        root.withdraw()
        page = ToolPage(root, registry=TaskRegistry(), title="测试")
        for status, warnings, error, expected in (
            (TaskState.SUCCEEDED, (), None, "Success"),
            (TaskState.SUCCEEDED, ("样例警告",), None, "Warning"),
            (TaskState.FAILED, (), FileNotFoundError("样例不存在"), "Error"),
            (TaskState.CANCELLED, (), None, "Info"),
        ):
            with self.subTest(expected=expected), patch("toolbox.widgets.messagebox.showerror"):
                page.clear_log()
                page._finish_snapshot(TaskSnapshot("fixture", "样例", status, warnings=warnings, error=error), None)
                self.assertEqual(page.result_message.cget("style"), f"{expected}.Result.TLabel")
                if warnings:
                    self.assertIn("1 条提示", page.result_message.cget("text"))
                    self.assertFalse(page.result_open.winfo_manager())
                if error:
                    self.assertNotIn("\n", page.result_message.cget("text"))
                    self.assertEqual(page.log_console.copy_button.cget("text"), "复制错误")

    def test_failure_reveals_the_inline_log_without_opening_a_dialog(self):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        root.geometry("900x560")
        surface = ttk.Frame(root)
        surface.pack(fill="both", expand=True)
        surface.fixed_actions_parent = ttk.Frame(root)
        surface.fixed_actions_parent.pack(fill="x")
        canvas = Mock()
        canvas.yview.return_value = (0.0, 1.0)
        canvas.winfo_width.return_value = 700
        root.page_viewport = SimpleNamespace(canvas=canvas, refresh=Mock(), reveal=Mock())
        page = ToolPage(surface, registry=TaskRegistry(), title="测试")
        page.pack(fill="both", expand=True)
        root.update()
        self.assertTrue(page.winfo_viewable())
        page.log_console.begin()
        page.toggle_log()
        page.log_console.append("Error: fixture\n后续输出")
        self.assertIn("后续输出", page.log_console.inline_text.cget("text"))
        root.page_viewport.reveal.reset_mock()
        snapshot = TaskSnapshot("fixture", "样例", TaskState.FAILED, error=ValueError("fixture"))
        with patch("toolbox.widgets.messagebox.showerror") as modal:
            page._finish_snapshot(snapshot, None)
        modal.assert_not_called()
        self.assertEqual(page.log_console.winfo_manager(), "grid")
        self.assertIn("Error: fixture", page.log_console.inline_text.cget("text"))
        self.assertIsInstance(page.log_console.inline_text, ttk.Label)
        root.page_viewport.reveal.assert_called_once_with(page.log_console.header)
