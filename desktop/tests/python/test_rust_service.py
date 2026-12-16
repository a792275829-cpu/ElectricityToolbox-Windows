"""Real protocol/lifecycle tests for the Rust headless task service."""
from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "电力工具箱")]
from toolbox_platform import hidden_process_options, process_is_alive

SERVICE = Path(os.environ.get("TOOLBOX_SERVICE_BINARY", str(ROOT / "电力工具箱/bin" / ("toolbox-service.exe" if os.name == "nt" else "toolbox-service"))))
TOOLBOX_TEST_TAGS = ("gui",)


@unittest.skipUnless(SERVICE.is_file(), "build native/price-xlsx first (Rust task service)")
class RustServiceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="rust-service-中文 ")
        self.workspace = Path(self.directory.name)
        self.script = self.workspace / "上网电量抓取/export_online_energy.py"
        self.script.parent.mkdir()
        self.script.write_text('print("中文任务日志",flush=True)\n', encoding="utf-8")
        environment = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        if self._testMethodName == 'test_wps_login_browser_survives_with_empty_path':
            environment['PATH'] = ''
        code_root = ROOT
        if self._testMethodName.startswith("test_wps_"):
            code_root = self.workspace
            for path in ROOT.glob("toolbox_*.py"):
                shutil.copy2(path, code_root)
            for directory in ("desktop/python", "电力工具箱/toolbox"):
                shutil.copytree(ROOT / directory, code_root / directory,
                                ignore=shutil.ignore_patterns("__pycache__"))
        self.process = subprocess.Popen([str(SERVICE), "--workspace", str(self.workspace),
            "--code-root", str(code_root), "--python", sys.executable], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
            env=environment,
            **hidden_process_options())
        self.sequence = 0
        self.assertEqual(json.loads(self.process.stdout.readline())["event"]["kind"], "service-ready")

    def tearDown(self):
        if hasattr(self, "process"):
            if self.process.poll() is None:
                try:
                    self.call("shutdown", {"cancel": True})
                except Exception:
                    self.process.stdin.close()
                try:
                    self.process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=5)
            for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
                if not stream.closed:
                    stream.close()
        self.directory.cleanup()

    def call(self, method, params=None):
        self.sequence += 1
        self.process.stdin.write(json.dumps(dict(id=self.sequence, method=method, params=params or {}), ensure_ascii=False) + "\n")
        self.process.stdin.flush()
        while line := self.process.stdout.readline():
            row = json.loads(line)
            if row.get("id") == self.sequence:
                if "error" in row:
                    raise ValueError(row["error"])
                return row["result"]
        self.fail("Rust service exited without a reply")

    def start(self, **changes):
        params = dict(tool_id="online-energy", action="run", request_id="request-1", values={"start_date": "2026-10-27", "end_date": "2026-10-27"})
        params.update(changes)
        return self.call("start", params)

    def finish(self, task_id, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            task = next(task for task in self.call("tasks") if task["id"] == task_id)
            if task["state"] not in {"created", "running", "cancelling"}:
                return task
            time.sleep(.02)
        self.fail(f"Task did not finish: {task}; events={self.call('events')}")

    def test_business_result_is_independent_of_stdout_copy(self):
        import openpyxl

        output = self.workspace / "真实结果.xlsx"
        source = (
            "import sys\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "from openpyxl import Workbook\n"
            "from toolbox_task_output import record_task_output\n"
            "print('无数据：这是与业务状态无关的测试文字')\n"
            "book = Workbook()\nbook.active['A1'] = 0.125\nbook.active['A1'].number_format = '0.0%'\n"
            f"book.save({str(output)!r})\nbook.close()\n"
            f"record_task_output(outputs=[{str(output)!r}], warnings=['有一条结构化提示'])\n"
        )
        self.script.write_text(source, encoding="utf-8")
        result = self.finish(self.start())
        self.assertEqual(result["state"], "succeeded", result)
        self.assertEqual(result["result"]["outputs"], [str(output.resolve())])
        self.assertEqual(result["result"]["warnings"], ["有一条结构化提示"])
        book = openpyxl.load_workbook(output, read_only=True, data_only=True)
        try:
            self.assertEqual((book.active["A1"].value, book.active["A1"].number_format), (0.125, "0.0%"))
        finally:
            book.close()

    def test_wps_save_timeout_releases_operation_and_service_can_exit_and_restart(self):
        from openpyxl import Workbook
        from toolbox.ui_tasks import RemoteTaskRegistry
        from types import SimpleNamespace

        source_file = self.workspace / '来源.xlsx'
        workbook = Workbook()
        workbook.active.title = '来源'
        workbook.active['A1'] = 42
        workbook.save(source_file)
        workbook.close()
        target = self.workspace / 'wps自动/wps_operations.py'
        target.parent.mkdir()
        source = (ROOT / 'wps自动/wps_operations.py').read_text(encoding='utf-8')
        # Use production writing/readback, registry and owned worker processes.
        # Only browser connection and the WPS endpoint use isolated fixtures.
        source += '''
WPS_OPERATION_TIMEOUT_SECONDS = 3
WPS_INTERFACE_TIMEOUT_SECONDS = .15
def open_browser_context(playwright, *args, **kwargs):
    browser = playwright.chromium.launch(headless=True)
    context = browser.new_context()
    html = """<script>
      const cells = {};
      window.WPSOpenApi = {
        EtApplication: () => ({Ready: Promise.resolve(true), Worksheets: name => ({
          Range: address => ({MergeCells: false,
            get Value() { return cells[address]; },
            set Value(value) { cells[address] = value; }
          })
        })}),
        save: () => new Promise(() => {})
      };
    </script>"""
    context.route('https://wps-test.invalid/**', lambda route: route.fulfill(content_type='text/html', body=html))
    return browser, context, True
'''
        target.write_text(source, encoding='utf-8')
        config = dict(browser_mode='cdp', overwrite=False, configs=[dict(name='隔离写入测试',
            kdocs_url='https://wps-test.invalid/document', local_file=str(source_file),
            regions=[dict(source_sheet='来源', source_start='A1', source_end='A1',
                          target_sheet='目标', target_start='B2', target_end='B2')])])
        registry = RemoteTaskRegistry(SimpleNamespace(call=self.call))
        logs = []
        with self.assertRaisesRegex(RuntimeError, '结果待核对'):
            registry.wps_action('run', config, [0], logs.append)
        self.assertFalse(registry._wps_operation_lock.locked())
        task = self.call('tasks')[-1]
        self.assertEqual(task['state'], 'failed', task)
        self.assertFalse(task['cancellable'])
        self.assertIn('WPS_OPERATION_TIMEOUT', task['error'])
        self.assertTrue(any('正在等待 WPS 保存完成' in line for line in logs))
        self.call('shutdown', {'cancel': True})
        self.process.wait(timeout=8)
        self.assertEqual(self.process.returncode, 0)
        restarted = subprocess.run([str(SERVICE), '--workspace', str(self.workspace),
            '--code-root', str(ROOT), '--python', sys.executable],
            input='{"id":1,"method":"ping"}\n{"id":2,"method":"shutdown","params":{"cancel":true}}\n',
            capture_output=True, text=True, encoding='utf-8', timeout=15, **hidden_process_options())
        self.assertEqual(restarted.returncode, 0, restarted.stderr)
        replies = [json.loads(line) for line in restarted.stdout.splitlines()]
        self.assertEqual(next(row for row in replies if row.get('id') == 1)['result']['protocol'], 3)
        self.assertTrue(next(row for row in replies if row.get('id') == 2)['result'])

    def test_protocol_and_streamed_worker_results_are_native(self):
        self.assertEqual(self.call("ping")["engine"], "rust")
        self.assertEqual(len(self.call("catalog")), 16)
        task_id = self.start()
        self.assertEqual(self.start(), task_id)
        task = self.finish(task_id)
        self.assertEqual(task["state"], "succeeded", task)
        self.assertTrue(task["result"])
        events = self.call("events", {"after": 0})
        self.assertTrue(any("中文任务日志" in row["message"] for row in events["events"]))
        self.assertEqual(self.call("events", {"after": events["cursor"]})["events"], [])
        with self.assertRaisesRegex(ValueError, "不同参数"):
            self.start(values={"start_date": "2026-10-28", "end_date": "2026-10-28"})

    def test_real_cancellation_owns_worker_business_and_descendant(self):
        self.script.write_text('import os,subprocess,sys,time\nchild=subprocess.Popen([sys.executable,"-c","import time;time.sleep(60)"],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\nprint(f"owned:{os.getpid()}:{os.getppid()}:{child.pid}",flush=True)\ntime.sleep(60)\n', encoding="utf-8")
        task_id = self.start()
        ready = None
        deadline = time.monotonic() + 15
        while ready is None and time.monotonic() < deadline:
            ready = next((row["message"].strip() for row in self.call("events")["events"] if row["message"].startswith("owned:")), None)
            time.sleep(.02)
        self.assertIsNotNone(ready)
        pids = [int(value) for value in ready.split(":")[1:]]
        self.assertTrue(self.call("cancel", {"task_id": task_id}))
        self.assertEqual(self.finish(task_id)["state"], "cancelled")
        self.assertTrue(all(not process_is_alive(pid) for pid in pids), pids)

    def test_failure_preserves_exit_code_and_redacts_sensitive_logs(self):
        self.script.write_text('print("password=do-not-leak",flush=True)\nraise RuntimeError("first-business-failure")\n', encoding="utf-8")
        task_id = self.start()
        task = self.finish(task_id)
        self.assertEqual(task["state"], "failed")
        self.assertIn("退出码 1", task["error"])
        self.assertIn("\nRuntimeError: first-business-failure\n", task["error"])
        self.assertIn("first-business-failure", task["error"])
        events = self.call("events")
        self.assertNotIn("do-not-leak", json.dumps(events, ensure_ascii=False))
        from toolbox.tasks.errors import RemoteTaskError
        streamed = "".join(row["message"] for row in events["events"] if row["kind"] == "log")
        self.assertNotIn("Traceback", RemoteTaskError(task["error"], streamed).log_details)

    def test_private_batch_upload_disables_cancel_while_external_write_runs(self):
        # Run a disposable Node uploader, never the real website uploader.
        from toolbox.runtime import ToolPaths
        uploader = ToolPaths(self.workspace).private_uploader
        uploader.parent.mkdir(parents=True)
        marker = self.workspace / "batch-completed.txt"
        next_batch = self.workspace / "next-batch.txt"
        ready = self.workspace / "batch-started.txt"
        release = self.workspace / "batch-release.txt"
        uploader.write_text(
            "import fs from 'node:fs';\n"
            "const cancel = process.env.TOOLBOX_TASK_CANCEL_FILE;\n"
            f"fs.writeFileSync({json.dumps(str(ready))}, cancel);\n"
            f"for (let i = 0; i < 500 && !fs.existsSync({json.dumps(str(release))}); i++) {{\n"
            "  await new Promise(resolve => setTimeout(resolve, 20));\n"
            "}\n"
            f"fs.writeFileSync({json.dumps(str(marker))}, 'complete');\n"
            "if (fs.existsSync(cancel)) process.exit(130);\n"
            f"fs.writeFileSync({json.dumps(str(next_batch))}, 'retained');\n", encoding="utf-8")
        file = self.workspace / "sample.xlsx"
        file.write_bytes(b'isolated fixture')
        task_id = self.start(tool_id='private-batch-upload', values=dict(files=[str(file)]), confirmed=True)
        snapshot = next(task for task in self.call('tasks') if task['id'] == task_id)
        self.assertFalse(snapshot['cancellable'])
        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(ready.exists())
        self.assertFalse(self.call('cancel', dict(task_id=task_id)))
        release.write_text('go', encoding='utf-8')
        result = self.finish(task_id)
        self.assertEqual(result['state'], 'succeeded', result)
        self.assertEqual(marker.read_text(), 'complete')
        self.assertEqual(next_batch.read_text(), 'retained')
        self.assertFalse(Path(ready.read_text(encoding="utf-8")).exists())

    def test_cli_login_errors_reach_snapshot_and_ui_classification(self):
        from toolbox.tasks.errors import RemoteTaskError, classify_error
        for kind, category, exit_code in (("verification", "authentication", 1), ("network", "network", 7)):
            self.script.write_text(
                "import os,sys\n"
                f"sys.path.insert(0, {str(ROOT)!r})\n"
                "from toolbox_qingneng_login import LoginError\n"
                "from toolbox_cli_login import emit_login_error\n"
                "assert os.environ.get('TOOLBOX_CLI_PROTOCOL') == '1'\n"
                f"error=LoginError({kind!r}, 'review-login-failure password=synthetic-secret')\n"
                f"emit_login_error(error)\nsys.exit({exit_code})\n", encoding="utf-8")
            task_id = self.start(request_id="login-" + kind)
            task = self.finish(task_id)
            self.assertEqual(task["state"], "failed", task)
            detail = task["error_detail"]
            self.assertEqual(detail["login_kind"], kind)
            self.assertEqual(detail["code"], category)
            self.assertEqual(detail["tool_id"], "online-energy")
            self.assertEqual(detail["action"], "run")
            self.assertEqual(detail["exit_code"], exit_code)
            self.assertNotIn("synthetic-secret", json.dumps(task, ensure_ascii=False))
            error = RemoteTaskError(task["error"], details=detail)
            self.assertEqual(classify_error(error).category.value, category)
            events = self.call("events")
            self.assertFalse(any(row["task_id"] == task_id and row["message"].startswith("TOOLBOX_ERROR=")
                for row in events["events"]))
        self.script.write_text('print("done",flush=True)\n', encoding="utf-8")
        task = self.finish(self.start(request_id="after-login-failures"))
        self.assertEqual(task["state"], "succeeded", task)
        self.assertIsNone(task["error_detail"])

    def test_workbook_update_accepts_cancellation_and_keeps_original(self):
        target = self.workspace / "市场表更新/update_market_table.py"
        target.parent.mkdir()
        target.write_text(
            "import os, time\nfrom pathlib import Path\n"
            "cancel = Path(os.environ['TOOLBOX_TASK_CANCEL_FILE'])\n"
            "print('准备中', flush=True)\n"
            "for _ in range(300):\n"
            "    if cancel.exists(): raise SystemExit(130)\n"
            "    time.sleep(.02)\n"
            "Path('市场.xlsx').write_bytes(b'unexpected replacement')\n",
            encoding="utf-8")
        workbook = self.workspace / "市场.xlsx"
        workbook.write_bytes(b"original")
        task_id = self.start(tool_id="market-table", values={"run_date": "2026-10-27", "workbook": str(workbook)})
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if any(row["message"].strip() == "准备中" for row in self.call("events")["events"]):
                break
            time.sleep(.02)
        else:
            self.fail("Work is not ready for cancellation")
        self.assertTrue(self.call("cancel", {"task_id": task_id}))
        self.assertEqual(self.finish(task_id)["state"], "cancelled")
        self.assertEqual(workbook.read_bytes(), b"original")

    def test_bounded_journal_and_invalid_cursor(self):
        self.script.write_text('for n in range(2200):print(f"line-{n}")\n', encoding="utf-8")
        self.finish(self.start())
        batch = self.call("events", {"after": 0})
        self.assertTrue(batch["truncated"])
        self.assertLessEqual(len(batch["events"]), 2000)
        self.assertGreater(batch["cursor"], 2200)
        with self.assertRaisesRegex(ValueError, "游标"):
            self.call("events", {"after": -1})

    def test_fast_parent_exit_reaps_independent_stdio_descendant(self):
        self.script.write_text('import subprocess,sys\nchild=subprocess.Popen([sys.executable,"-c","import time;time.sleep(60)"],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\nprint(f"descendant:{child.pid}",flush=True)\n', encoding="utf-8")
        task_id = self.start()
        self.assertEqual(self.finish(task_id)["state"], "succeeded")
        line = next(row["message"] for row in self.call("events")["events"] if row["message"].startswith("descendant:"))
        self.assertFalse(process_is_alive(int(line.strip().split(":")[1])))

    @unittest.skipUnless(os.name == "nt", "Windows managed browser lifetime")
    def test_wps_login_window_survives_completed_workers_and_status_checks(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import socket
        import threading
        from toolbox_platform import find_windows_browser
        browser = find_windows_browser()
        if browser is None:
            self.skipTest("Chrome/Edge or Playwright Chromium is required")

        class LoginFixture(BaseHTTPRequestHandler):
            def do_GET(self):
                content = (b'{"result":"userNotLogin"}' if self.path == '/status'
                           else b'<html><title>WPS login lifetime fixture</title>Please log in</html>')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json' if self.path == '/status' else 'text/html')
                self.end_headers()
                self.wfile.write(content)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), LoginFixture)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        with socket.socket() as reserved:
            reserved.bind(('127.0.0.1', 0))
            cdp = f'http://127.0.0.1:{reserved.getsockname()[1]}'
        base = f'http://127.0.0.1:{server.server_port}'
        target = self.workspace / 'wps自动/wps_operations.py'
        target.parent.mkdir()
        # Keep the real browser, workflow, worker and Windows job cleanup. Only
        # the remote login endpoint and executable discovery use local fixtures.
        source = (ROOT / 'wps自动/wps_operations.py').read_text(encoding='utf-8')
        source += f'\nWPS_LOGIN_STATUS_URL = {base + "/status"!r}\nfind_windows_browser = lambda: Path({str(browser)!r})\n'
        target.write_text(source, encoding='utf-8')
        config = json.dumps(dict(browser_mode='managed_cdp', cdp_url=cdp))
        values = dict(config=config, operation=json.dumps(dict(initial_url=base + '/login')))
        pid = None
        try:
            task = self.finish(self.start(tool_id='wps-writer', action='login', values=values), timeout=60)
            self.assertEqual(task['state'], 'succeeded', task)
            self.assertEqual(task['result']['state'], 'logged_out', task)
            pid = int((target.parent / 'wps-chrome.pid').read_text())
            self.assertTrue(process_is_alive(pid), 'WPS login browser was killed when its worker completed')
            for index in range(2):
                task = self.finish(self.start(tool_id='wps-writer', action='status',
                    values=dict(config=config), request_id=f'wps-status-{index}'), timeout=60)
                self.assertEqual(task['state'], 'succeeded', task)
                self.assertEqual(task['result']['state'], 'logged_out', task)
                self.assertEqual(pid, int((target.parent / 'wps-chrome.pid').read_text()))
                self.assertTrue(process_is_alive(pid), 'Status check closed the login window')
            self.call('shutdown', {'cancel': True})
            self.process.wait(timeout=8)
            self.assertTrue(process_is_alive(pid), 'Service exit closed the dedicated login browser')
        finally:
            if pid is None and (target.parent / 'wps-chrome.pid').exists():
                pid = int((target.parent / 'wps-chrome.pid').read_text())
            if pid and process_is_alive(pid):
                # 清理阶段仅作尽力而为的关闭，避免浏览器拒绝 CDP 连接时掩盖真正的用例结果。
                try:
                    from playwright.sync_api import sync_playwright
                    with sync_playwright() as playwright:
                        connection = playwright.chromium.connect_over_cdp(cdp, timeout=5000)
                        connection.new_browser_cdp_session().send('Browser.close')
                except Exception:
                    pass
                finally:
                    deadline = time.monotonic() + 5
                    while process_is_alive(pid) and time.monotonic() < deadline:
                        time.sleep(.05)
                    if process_is_alive(pid):
                        subprocess.run(['taskkill', '/PID', str(pid), '/T', '/F'],
                            capture_output=True, **hidden_process_options())
                        deadline = time.monotonic() + 5
                        while process_is_alive(pid) and time.monotonic() < deadline:
                            time.sleep(.05)
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    @unittest.skipUnless(os.name == 'nt', 'Windows browser discovery without PATH')
    def test_wps_login_browser_survives_with_empty_path(self):
        self.test_wps_login_window_survives_completed_workers_and_status_checks()

    def test_host_disconnect_waits_for_cooperative_write(self):
        marker = self.workspace / "completed.txt"
        target = self.workspace / "市场表更新/update_market_table.py"
        target.parent.mkdir()
        target.write_text(f'import time\nfrom pathlib import Path\ntime.sleep(.5)\nPath({str(marker)!r}).write_text("complete")\n', encoding="utf-8")
        workbook = self.workspace / "市场.xlsx"
        workbook.touch()
        self.start(tool_id="market-table", values={"run_date": "2026-10-27", "workbook": str(workbook)})
        self.process.stdin.close()
        self.process.wait(timeout=10)
        self.assertEqual(self.process.returncode, 0)
        self.assertEqual(marker.read_text(), "complete")

    def test_invalid_json_is_redacted_and_transport_recovers(self):
        self.process.stdin.write('password=do-not-echo\n')
        self.process.stdin.flush()
        reply = json.loads(self.process.stdout.readline())
        self.assertIsNone(reply["id"])
        self.assertNotIn("do-not-echo", reply["error"])
        self.assertEqual(self.call("ping")["protocol"], 3)

    def test_maintenance_reservation_rejects_start_before_engine_launch(self):
        self.assertTrue(self.call("prepare_update"))
        with self.assertRaisesRegex(ValueError, "正在更新"):
            self.start()
        self.assertEqual(self.call("tasks"), [])
        self.assertTrue(self.call("abort_update"))
        self.assertEqual(self.finish(self.start())["state"], "succeeded")

    def test_invalid_cursor_types_are_not_treated_as_missing(self):
        for value in (None, True, 1.0, "0"):
            with self.subTest(cursor=value), self.assertRaisesRegex(ValueError, "游标"):
                self.call("events", {"after": value})
