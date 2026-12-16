from __future__ import annotations

import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
import gc
from pathlib import Path
from unittest.mock import patch


class ToolPageTaskTests(unittest.TestCase):
    def setUp(self) -> None:
        try:
            self.root = tk.Tk()
            self.root.withdraw()
        except tk.TclError as exc:
            self.skipTest(f"Tk unavailable: {exc}")
        from toolbox.runtime import TaskRegistry
        from toolbox.widgets import ToolPage

        self.registry = TaskRegistry()
        self.page = ToolPage(self.root, registry=self.registry, title="测试")

    def tearDown(self) -> None:
        if hasattr(self, "page"):
            self.registry.terminate_all()
            self.page.destroy()
            self.root.destroy()
            gc.collect()

    def wait_for(self, predicate, timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.root.update_idletasks()
            self.page._poll_queues()
            if predicate():
                return True
            time.sleep(0.01)
        return False

    def test_new_run_hides_previous_result_until_new_result_arrives(self) -> None:
        self.page.show_results("上次结果", ["旧样例.xlsx"])
        self.assertEqual("grid", self.page.result.winfo_manager())
        release = threading.Event()
        try:
            self.page.run_in_thread(
                lambda: release.wait(2), status="运行样例",
                on_success=lambda _value: self.page.show_results("新结果", ["新样例.xlsx"]),
            )
            self.assertEqual("", self.page.result.winfo_manager())
        finally:
            release.set()
        self.assertTrue(self.wait_for(lambda: not self.page.busy))
        self.assertEqual("grid", self.page.result.winfo_manager())
        self.assertEqual("新结果 · 输出 1 个文件", self.page.result_message.cget("text"))

    def test_background_failure_keeps_error_but_does_not_interrupt_active_page(self) -> None:
        from toolbox.tasks import TaskSnapshot, TaskState

        self.root.deiconify()
        self.root.update()
        snapshot = TaskSnapshot("failed", "样例", TaskState.FAILED, error=FileNotFoundError("文件不存在"))
        with patch("toolbox.widgets.messagebox.showerror") as dialog:
            self.page._finish_snapshot(snapshot, None)
            dialog.assert_not_called()
            self.assertIn("执行失败", self.page.status_var.get())
            self.assertIn("找不到输入文件", self.page.log_console.summary.get())
            self.page.pack()
            self.root.update()
            self.page._finish_snapshot(snapshot, None)
            dialog.assert_called_once()

    def test_task_center_opens_active_and_has_recovery_for_failure(self) -> None:
        from unittest.mock import Mock
        from toolbox.tasks import TaskSnapshot, TaskState
        from toolbox.ui import TaskCenter

        self.registry._snapshots = {
            "running": TaskSnapshot("running", "仍在导出", TaskState.RUNNING, progress=0.4,
                                    source_page="导出上网电量"),
            "failed": TaskSnapshot("failed", "失败的更新", TaskState.FAILED,
                                   error=FileNotFoundError("文件不存在"), source_page="市场表更新"),
            "newest": TaskSnapshot("newest", "最新输出", TaskState.SUCCEEDED,
                                   outputs=("新样例.xlsx",)),
        }
        open_page = Mock()
        center = TaskCenter(self.root, self.registry, open_page=open_page)
        try:
            self.assertEqual("running", center._selected_task().task_id)
            self.assertIn("40%", center.title_var.get())
            center.table.selection_set("failed")
            center._sync_cancel_state()
            self.assertIn("找不到输入文件", center.detail_var.get())
            self.assertEqual("", center.cancel_button.winfo_manager())
            center.source_button.invoke()
            open_page.assert_called_once_with("市场表更新")
        finally:
            center.destroy()
            # These are synthetic snapshots, not registered workers.
            self.registry._snapshots = {}

    def test_background_logs_are_batched_and_trimmed(self) -> None:
        thread = threading.Thread(
            target=lambda: [self.page.append_log(f"line-{i}") for i in range(10_000)]
        )
        thread.start()
        thread.join()
        self.page._drain_log_queue()
        self.page.append_log(" ")
        lines = self.page.log_console.latest_label.cget("text").splitlines()
        self.assertEqual(1, len(lines))
        self.assertTrue(lines[-1].endswith("line-9999"))
        self.assertIn("line-0\n", self.page.log_console.contents())

    def test_process_output_uses_engine_and_page_recovers(self) -> None:
        self.page._poll_queues()
        self.assertIsNone(self.page._poll_after_id)
        with tempfile.TemporaryDirectory() as temp:
            release_file = Path(temp) / "continue"
            script = (
                "import pathlib, sys, time\n"
                "print('hello')\n"
                "while not pathlib.Path(sys.argv[1]).exists(): time.sleep(0.02)\n"
            )
            self.page.run_process(
                [sys.executable, "-c", script, str(release_file)],
                cwd=Path.cwd(),
                status="运行测试",
            )
            self.assertIsNotNone(self.page._poll_after_id)
            self.assertTrue(self.wait_for(lambda: self.page.log_console.latest_label.cget("text").endswith("hello")))
            self.assertTrue(self.page.busy)
            release_file.touch()
            self.assertTrue(self.wait_for(lambda: not self.page.busy))
        self.page._drain_log_queue()
        self.assertIn("hello", self.page.log_console.contents())
        self.assertTrue(self.page.log_console.latest_label.cget("text").endswith("hello"))
        self.assertTrue(self.page.log_console.status.get().startswith("已完成 · 耗时"))
        self.assertEqual("已完成", self.page.status_var.get())
        self.assertIsNone(self.page._poll_after_id)

    def test_busy_page_has_only_one_poller_and_destroy_cancels_it(self) -> None:
        from toolbox.widgets import ToolPage

        page = ToolPage(self.root, registry=self.registry)
        release = threading.Event()
        page._poll_queues()
        page.run_in_thread(lambda: release.wait(3), status="后台测试")
        callback = page._poll_after_id
        try:
            page._schedule_poll()
            page._schedule_poll()
            self.assertEqual(callback, page._poll_after_id)
            page.destroy()
            self.assertNotIn(callback, self.root.tk.call("after", "info"))
        finally:
            release.set()

    def test_log_backlog_yields_and_completion_waits_for_remaining_output(self) -> None:
        from toolbox.tasks import TaskSnapshot, TaskState

        for index in range(1000):
            self.page._log_queue.put(f"line-{index}\n")
        completed = []
        self.page._completion_queue.put((
            TaskSnapshot("done", "测试", TaskState.SUCCEEDED),
            lambda _result: completed.append(True),
        ))
        self.page._poll_queues()
        self.assertEqual(800, self.page._log_queue.qsize())
        self.assertEqual([], completed)
        navigated = []
        self.root.after(0, lambda: navigated.append(True))
        self.root.update()
        self.assertEqual([True], navigated)
        while not completed:
            self.page._poll_queues()
        contents = self.page.log_console.contents()
        self.assertLess(contents.index("line-999"), contents.index("已完成"))
        self.assertEqual(1, len(completed))

    def test_large_messages_also_limit_each_poll(self) -> None:
        for _ in range(20):
            self.page._log_queue.put("x" * 32_000 + "\n")
        self.page._poll_queues()
        self.assertEqual(18, self.page._log_queue.qsize())

    def test_destroy_persists_backlog_without_rendering(self) -> None:
        from toolbox.widgets import ToolPage
        page = ToolPage(self.root, registry=self.registry)
        with tempfile.TemporaryDirectory() as folder:
            page.log_console.directory = Path(folder)
            for index in range(1000):
                page._log_queue.put(f"record-{index}\n")
            page._poll_queues()
            path = page.log_console.path
            self.assertEqual(800, page._log_queue.qsize())
            with patch.object(page.log_console.latest_label, "configure", side_effect=AssertionError("Shutdown rendered logs")):
                page.destroy()
            saved = path.read_text()
            self.assertEqual(1000, saved.count("record-"))
            self.assertIn("record-999\n", saved)

    def test_hidden_busy_page_pauses_animation_and_resumes_without_losing_state(self) -> None:
        def animation_timers():
            scripts = [tuple(map(str, self.root.tk.splitlist(self.root.tk.call("after", "info", item)[0])))
                       for item in self.root.tk.call("after", "info")]
            return [script for script in scripts
                    if script[:2] == ("ttk::progressbar::Autoincrement", str(self.page.progress))]

        self.page.set_busy(True, "后台运行")
        self.assertEqual([], animation_timers())
        self.page.pack()
        self.root.deiconify()
        self.root.update()
        self.assertEqual(1, len(animation_timers()))
        self.assertEqual("80", animation_timers()[0][2])
        self.page.pack_forget()
        self.root.update_idletasks()
        self.assertTrue(self.page.busy)
        self.assertEqual("后台运行", self.page.status_var.get())
        self.assertEqual([], animation_timers())
        self.page.pack()
        self.root.update_idletasks()
        self.assertEqual(1, len(animation_timers()))
        self.page.set_busy(False)
        self.assertEqual([], animation_timers())

    def test_cancel_button_cancels_owned_process(self) -> None:
        self.page.run_process(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=Path.cwd(),
            status="长任务",
        )
        self.assertIsNotNone(self.page.current_task_id)
        self.page.cancel_current_task()
        self.assertTrue(self.wait_for(lambda: not self.page.busy, timeout=5))
        self.assertEqual("已取消", self.page.status_var.get())


if __name__ == "__main__":
    unittest.main()
