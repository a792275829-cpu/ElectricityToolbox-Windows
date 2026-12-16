from __future__ import annotations

import gc
import time
import tkinter as tk
import unittest
from pathlib import Path
from tkinter import ttk
from unittest import mock

TOOLBOX_TEST_TAGS = ("gui",)


def descendants(widget: tk.Misc):
    for child in widget.winfo_children():
        yield child
        yield from descendants(child)


class WpsToolbarLayoutTests(unittest.TestCase):
    def test_region_dialog_keeps_missing_field_error_inline(self) -> None:
        from toolbox.ui.theme import configure_theme
        from wps自动.wps_excel_to_kdocs_gui import RegionDialog

        root = tk.Tk()
        self.addCleanup(root.destroy)
        configure_theme(ttk.Style(root))
        root.update()
        result = []

        def inspect():
            dialog = next(widget for widget in root.winfo_children() if isinstance(widget, RegionDialog))
            if root.grab_current() is not dialog:
                root.after(20, inspect)
                return
            try:
                dialog.on_ok()
                result.append(dialog.form_rows["source_start"].message.cget("text"))
            finally:
                dialog.destroy()

        root.after(100, inspect)
        dialog = RegionDialog(root, "添加区域", local_sheets=["来源"], online_sheets=["目标"])
        self.assertIsNone(dialog.result)
        self.assertEqual(result, ["请填写来源起始单元格。"])

    def test_wide_columns_stay_inside_table_in_toolbox_shell(self) -> None:
        from toolbox.app import ToolboxApp
        from toolbox.runtime import ToolPaths, load_module

        workspace = Path(__file__).resolve().parents[2]
        module = load_module("wps_shell_layout_test", ToolPaths(workspace).wps_writer)
        with (
            mock.patch("toolbox.app.configure_dpi"),
            mock.patch("toolbox.pages.load_module", return_value=module),
            mock.patch("toolbox.ui.credentials_panel.CredentialStore.load", return_value={}),
            mock.patch.object(module.WpsWriterFrame, "load_initial_config"),
            mock.patch.object(module.WpsWriterFrame, "_schedule_login_check"),
        ):
            app = ToolboxApp(workspace=workspace, check_updates=lambda: None)
            self.addCleanup(app.destroy)
            app.show_page("WPS写入工具")

            def settle():
                deadline = time.monotonic() + 0.6
                while time.monotonic() < deadline:
                    app.update()
                    time.sleep(0.01)

            deadline = time.monotonic() + 5
            while not hasattr(app.pages["WPS写入工具"], "writer_frame") and time.monotonic() < deadline:
                app.update()
                time.sleep(0.01)
            page = app.pages["WPS写入工具"]
            frame = page.writer_frame
            frame.selection_status.set("已选择：" + "每日生产经营情况汇总表" * 8)
            for width, height in (app.minsize(), (app.winfo_width(), app.winfo_height())):
                for rail_visible in (True, False):
                    with self.subTest(size=(width, height), rail_visible=rail_visible):
                        if app.right_rail_visible != rail_visible:
                            app.toggle_right_rail()
                        app.geometry(f"{width}x{height}")
                        settle()
                        view = app.page_viewport
                        self.assertEqual(view.horizontal.winfo_manager(), "", (
                            app.winfo_width(), view.canvas.winfo_width(), page.winfo_reqwidth()
                        ))
                        self.assertEqual(view.canvas.xview(), (0.0, 1.0))
                        self.assertLessEqual(page.winfo_reqwidth(), view.canvas.winfo_width())
                        for button in (frame.preview_button, frame.write_button):
                            self.assertTrue(button.winfo_ismapped())
                            self.assertGreaterEqual(button.winfo_rootx(), app.work_area.winfo_rootx())
                            self.assertLessEqual(button.winfo_rootx() + button.winfo_width(),
                                                 app.work_area.winfo_rootx() + app.work_area.winfo_width())

    def test_all_document_config_buttons_fit_at_520_pixels(self) -> None:
        try:
            root = tk.Tk()
            root.geometry("520x720")
        except tk.TclError as exc:
            self.skipTest(f"Tk unavailable: {exc}")
        from toolbox.runtime import ToolPaths, load_module
        from toolbox.ui.theme import configure_theme

        configure_theme(ttk.Style(root))

        paths = ToolPaths(Path(__file__).resolve().parents[2])
        module = load_module("wps_responsive_toolbar_test", paths.wps_writer)
        with mock.patch.object(module, "load_config", return_value={}):
            frame = module.WpsWriterFrame(root)
        frame.pack(fill="both", expand=True)
        root.update()

        expected = {
            "添加配置", "编辑", "删除", "上移", "下移", "预览", "开始写入",
        }
        buttons = {
            str(widget.cget("text")): widget
            for widget in descendants(frame)
            if isinstance(widget, module.ttk.Button)
            and str(widget.cget("text")) in expected
        }
        self.assertEqual(expected, set(buttons))
        more = frame.more_config_button
        self.assertEqual(more.winfo_height(), buttons["删除"].winfo_height())
        left = frame.winfo_rootx()
        right = left + frame.winfo_width()
        for button in (*buttons.values(), more):
            with self.subTest(button=button.cget("text")):
                self.assertTrue(button.winfo_ismapped())
                self.assertGreaterEqual(button.winfo_rootx(), left)
                self.assertLessEqual(button.winfo_rootx() + button.winfo_width(), right)

        def open_config_menu():
            more.focus_force()
            more.event_generate("<Down>")
            root.update()
            popup = more.grab_current()
            self.assertIsInstance(popup, tk.Toplevel)
            return popup, [widget for widget in descendants(popup) if isinstance(widget, ttk.Button)]

        with mock.patch.object(frame, "import_config") as import_config:
            popup, items = open_config_menu()
            self.assertEqual(["复制所选配置", "导入配置", "导出配置"],
                             [item.cget("text") for item in items])
            self.assertTrue(all(item.cget("style") == "MenuItem.TButton" for item in items))
            self.assertEqual(popup.winfo_rootx(), more.winfo_rootx())
            self.assertIs(root.focus_get(), items[0])
            items[0].event_generate("<Down>")
            root.update()
            self.assertIs(root.focus_get(), items[1])
            items[1].event_generate("<Return>")
            root.update()
            import_config.assert_called_once_with()
            self.assertFalse(popup.winfo_exists())
            self.assertIs(root.focus_get(), more)

        popup, items = open_config_menu()
        items[0].event_generate("<Escape>")
        root.update()
        self.assertFalse(popup.winfo_exists())
        self.assertIsNone(root.grab_current())

        popup, _ = open_config_menu()
        popup.event_generate("<ButtonPress-1>", x=-6, y=5)
        root.update()
        self.assertFalse(popup.winfo_exists())

        self.assertIn(frame.overwrite_check, list(descendants(frame.execution_toolbar)))
        self.assertFalse(frame.overwrite_selected.get())
        frame.apply_runtime_config({"overwrite": False, "configs": []})
        self.assertTrue(frame.current_runtime_config()["overwrite"])
        region = module.RegionRow("源表", "A1", "B2", "目标表", "C3", "D4")
        frame.configs = [module.DocumentConfig(f"配置 {index}", "", "", [region]) for index in range(3)]
        frame.refresh_tree()
        frame.select_config_indexes([0, 2])

        for remote in (False, True):
            with (
                self.subTest(remote=remote),
                mock.patch.object(frame, "task_registry", mock.Mock(remote_business=remote)),
                mock.patch.object(frame, "selected_config_indexes", return_value=[0, 2]),
                mock.patch.object(frame, "_local_operation") as local_operation,
                mock.patch.object(frame, "_remote_write") as remote_write,
                mock.patch("电力工具箱.toolbox.page_support.confirm_submission", side_effect=[False, True]) as confirm,
            ):
                operation, other = (remote_write, local_operation) if remote else (local_operation, remote_write)
                buttons["开始写入"].invoke()
                operation.assert_not_called()
                targets = confirm.call_args.args[4]
                self.assertEqual("info", confirm.call_args.kwargs["risk_level"])
                self.assertIn("仅填写空白单元格", dict(confirm.call_args.kwargs["summary_rows"])["写入策略"])
                self.assertEqual("配置 0", targets[0][0])
                self.assertEqual("配置 2", targets[1][0])
                self.assertIn("目标表!C3:D4", targets[0][1])
                buttons["预览"].invoke()
                self.assertEqual(confirm.call_count, 1)
                operation.assert_called_once_with([0, 2], preview=True, overwrite=False)
                operation.reset_mock()
                buttons["开始写入"].invoke()
                self.assertEqual(confirm.call_count, 2)
                operation.assert_called_once_with([0, 2], preview=False, overwrite=False)
                other.assert_not_called()

        tree_top = frame.tree.winfo_rooty()
        tree_bottom = tree_top + frame.tree.winfo_height()
        self.assertLess(more.winfo_rooty(), tree_top)
        self.assertLessEqual(more.winfo_rootx() + more.winfo_width(), right)
        for text in ("添加配置", "编辑", "删除", "上移", "下移"):
            with self.subTest(toolbar_button=text):
                self.assertLess(buttons[text].winfo_rooty(), tree_top)
        for text in ("预览", "开始写入"):
            with self.subTest(execution_button=text):
                self.assertGreaterEqual(buttons[text].winfo_rooty(), tree_bottom)

        frame.destroy()
        root.destroy()
        gc.collect()

    def test_wps_page_shows_only_the_module_specific_log(self) -> None:
        try:
            root = tk.Tk()
            root.geometry("1000x760")
        except tk.TclError as exc:
            self.skipTest(f"Tk unavailable: {exc}")
        from toolbox.pages import WpsWriterPage
        from toolbox.runtime import TaskRegistry, ToolPaths
        from toolbox.ui.theme import configure_theme

        configure_theme(ttk.Style(root))

        paths = ToolPaths(Path(__file__).resolve().parents[2])
        page = WpsWriterPage(root, paths, TaskRegistry())
        page.pack(fill="both", expand=True)
        deadline = time.monotonic() + 5
        while not hasattr(page, "writer_frame") and time.monotonic() < deadline:
            root.update()
            time.sleep(0.01)
        self.assertTrue(hasattr(page, "writer_frame"))
        root.update_idletasks()

        self.assertEqual(page.footer.winfo_manager(), "")
        self.assertEqual(page.actions.winfo_manager(), "")
        self.assertIsNot(page.log_console.latest_label, page.writer_frame.log_console.latest_label)

        from toolbox_log_console import LogConsole

        visible_consoles = [widget for widget in descendants(page)
                            if isinstance(widget, LogConsole) and widget.winfo_ismapped()]
        self.assertEqual(1, len(visible_consoles))
        visible_log_frames = [
            str(widget.cget("text"))
            for widget in descendants(page)
            if isinstance(widget, ttk.LabelFrame) and widget.winfo_ismapped()
        ]
        self.assertIs(visible_consoles[0], page.writer_frame.log_console)
        self.assertNotIn("操作日志", visible_log_frames)

        page.destroy()
        root.destroy()
        gc.collect()


if __name__ == "__main__":
    unittest.main()
