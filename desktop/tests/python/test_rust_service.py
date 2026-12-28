"""Real protocol/lifecycle tests for the Rust headless task service."""
from pathlib import Path
from contextlib import closing
from datetime import datetime, timedelta
import hashlib
import json
import os
import shutil
import sqlite3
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
        environment = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
                       "TOOLBOX_DATA_ROOT": str(self.workspace), "TOOLBOX_CODE_ROOT": str(self.workspace)}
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
        self.environment = environment
        self.code_root = code_root
        self.launch()

    def launch(self, *extra):
        self.process = subprocess.Popen([str(SERVICE), "--workspace", str(self.workspace),
            "--code-root", str(self.code_root), "--python", getattr(self, "interpreter", sys.executable), *extra], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
            env=self.environment,
            **hidden_process_options())
        self.sequence = 0
        self.notifications = []
        self.assertEqual(json.loads(self.process.stdout.readline())["event"]["kind"], "service-ready")

    @property
    def history(self):
        return self.workspace / ".toolbox/task_history.sqlite3"

    def stop(self, crash=False):
        if crash:
            self.process.kill()
        else:
            self.assertTrue(self.call("shutdown", {"cancel": True}))
        self.process.wait(timeout=10)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            stream.close()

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
            if "event" in row:
                self.notifications.append(row["event"]["kind"])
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

    def test_native_log_retention_only_cleans_managed_terminal_logs(self):
        folder = self.workspace / "logs/runs"
        folder.mkdir(parents=True)
        for index in range(202):
            (folder / f"sample{index}.log").touch()
        stale = folder / "old.log"
        stale.touch()
        os.utime(stale, (1_000_000_000, 1_000_000_000))
        (folder / "keep.txt").touch()
        task = self.finish(self.start())
        self.assertEqual(task["state"], "succeeded")
        log = Path(task["log_path"])
        self.assertTrue(log.is_file())
        self.assertRegex(log.name, r"^\d{8}_\d{6}_[0-9a-f]{8}\.log$")
        self.assertEqual(len(list(folder.glob("*.log"))), 204)
        ago = datetime.now() - timedelta(days=8)
        os.utime(log, (ago.timestamp(), ago.timestamp()))
        with closing(sqlite3.connect(self.history)) as db, db:
            db.execute("UPDATE tasks SET finished_at=? WHERE task_id=?", (ago.isoformat(), task["id"]))
        result = self.call("tasks.maintenance", {"action": "clean"})
        self.assertEqual(result["last_cleanup"]["logs"], 1)
        self.assertFalse(log.exists())
        self.assertEqual(len(list(folder.glob("*.log"))), 203)
        self.assertTrue(stale.exists())
        self.assertTrue((folder / "keep.txt").exists())

    def test_rust_python_share_request_identity_history_logs_and_manual_retry(self):
        from toolbox.service import ToolboxService
        self.script.write_text('print("password=synthetic-secret")\nraise RuntimeError("fixture failed")\n', encoding="utf-8")
        first = self.finish(self.start())
        self.assertTrue(first["can_retry"])
        self.assertFalse(first["pending_verification"])
        self.stop()
        service = ToolboxService(self.workspace)
        try:
            request = dict(tool_id="online-energy", action="run", request_id="request-1",
                           values=dict(end_date="2026-10-27", start_date="2026-10-27"))
            self.assertEqual(service.call("start", request), first["id"])
            self.assertEqual(service.snapshots()[0]["error_detail"]["exit_code"], 1)
            self.script.write_text('print("now works")\n', encoding="utf-8")
            second = service.call("start", dict(request, request_id="python-请求"))
            deadline = time.monotonic() + 15
            while service.registry.has_running_tasks() and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertEqual(service.registry.snapshot(second).state.value, "succeeded")
        finally:
            service.registry.shutdown()
        self.launch("--notify")
        self.assertEqual(self.start(request_id="python-请求"), second)
        self.assertEqual(self.start(), first["id"])
        self.assertEqual(len(self.call("tasks")), 2)
        with self.assertRaisesRegex(ValueError, "不同参数"):
            self.start(values={})
        args = dict(task_id=first["id"])
        logs = self.call("ui.logs.read", args)["lines"]
        self.assertIn("fixture failed", "\n".join(logs))
        self.assertNotIn("synthetic-secret", "\n".join(logs))
        self.assertNotIn(b"synthetic-secret", self.history.read_bytes())
        self.assertNotIn(b"python-", self.history.read_bytes())
        self.assertEqual(self.call("task.retry", args)["values"]["start_date"], "2026-10-27")
        third = self.call("retry", args)
        self.assertNotIn(third, (first["id"], second))
        self.assertEqual(self.finish(third)["state"], "succeeded")
        self.assertIn("tasks-changed", self.notifications)

    def test_task_center_pages_shared_history_without_replaying_or_evicting(self):
        from toolbox.service import ToolboxService
        log = self.workspace / "logs" / "archived.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("archived log\npassword=synthetic-secret", encoding="utf-8")
        timestamp = datetime.now().isoformat()
        with closing(sqlite3.connect(self.history)) as db, db:
            for index in range(56):
                meta = dict(name="测试任务", tool_id="online-energy", action="run", log_path=str(log),
                            replay=dict(tool_id="online-energy", action="run", values=dict(date="internal-value")))
                state = "failed" if index == 1 else "cancelled" if index == 2 else "succeeded"
                db.execute("INSERT INTO tasks(task_id,state,finished_at,pending_verification,metadata) VALUES(?,?,?,?,?)",
                           (str(index), state, timestamp, index == 0, json.dumps(meta)))
        python = ToolboxService(self.workspace)
        try:
            for call in (self.call, python.call):
                with self.subTest(service=call.__self__.__class__.__name__):
                    cached = call("tasks", {})
                    first = call("tasks.history", {})
                    self.assertEqual(len(first["items"]), 25)
                    self.assertEqual(first["next"], "31")
                    self.assertNotIn("internal-value", json.dumps(first))
                    # A newer completion must not shift the second page.
                    with closing(sqlite3.connect(self.history)) as db, db:
                        db.execute("INSERT INTO tasks(task_id,state,finished_at,pending_verification,metadata) VALUES(?,?,?,?,?)",
                                   ("recent", "succeeded", timestamp, 0, json.dumps(meta)))
                    second = call("tasks.history", dict(before=first["next"]))
                    third = call("tasks.history", dict(before=second["next"]))
                    self.assertIsNone(third["next"])
                    self.assertEqual([int(t["id"]) for t in first["items"] + second["items"] + third["items"]],
                                     list(reversed(range(56))))
                    with closing(sqlite3.connect(self.history)) as db, db:
                        db.execute("DELETE FROM tasks WHERE task_id='recent'")
                    for category, expected in (("attention", ["1", "0"]), ("pending", ["0"]),
                                               ("cancelled", ["2"]), ("unsuccessful", ["2", "1", "0"])):
                        page = call("tasks.history", dict(filter=category))
                        self.assertEqual([t["id"] for t in page["items"]], expected)
                        self.assertTrue(all(not t["can_retry"] for t in page["items"]))
                    self.assertEqual(call("tasks.history", dict(filter="succeeded", before="3"))["items"], [])
                    self.assertEqual(call("tasks", {}), cached)
                    lines = call("ui.logs.read", dict(task_id="0"))["lines"]
                    self.assertIn("archived log", lines)
                    self.assertNotIn("synthetic-secret", str(lines))
                    for invalid in (dict(before=True), dict(filter=[]), dict(filter="bogus")):
                        with self.assertRaises(ValueError):
                            call("tasks.history", invalid)
        finally:
            python.registry.shutdown()

    def test_actual_service_crash_is_recovered_once_and_never_replayed(self):
        from toolbox.tasks.history import TaskHistory
        marker = self.workspace / "started.txt"
        self.script.write_text(
            f'import os,time\nwith open({str(marker)!r},"a") as f: print(os.getpid(),file=f)\ntime.sleep(60)\n',
            encoding="utf-8")
        task = self.start()
        deadline = time.monotonic() + 15
        while (not marker.exists() or not marker.stat().st_size) and time.monotonic() < deadline:
            time.sleep(.02)
        worker = int(marker.read_text())
        self.assertEqual(TaskHistory(self.history).load(), [])
        with closing(sqlite3.connect(self.history)) as db:
            state, owner, data = db.execute("SELECT state,owner_pid,metadata FROM tasks").fetchone()
            self.assertEqual((state, owner), ("running", self.process.pid))
            self.assertIsNone(json.loads(data)["replay"])
        self.stop(crash=True)
        self.launch()
        recovered, = self.call("tasks")
        self.assertEqual((recovered["id"], recovered["state"]), (task, "failed"))
        self.assertEqual(recovered["error_detail"]["code"], "interrupted")
        self.assertTrue(recovered["pending_verification"])
        self.assertFalse(recovered["can_retry"])
        self.assertFalse(self.call("cancel", dict(task_id=task)))
        for method in ("task.retry", "retry"):
            with self.assertRaisesRegex(ValueError, "核对"):
                self.call(method, dict(task_id=task))
        self.assertEqual(self.start(), task)
        self.stop()
        self.launch()
        self.assertEqual(self.call("tasks"), [recovered])
        self.assertFalse(process_is_alive(worker))
        self.assertEqual(marker.read_text().splitlines(), [str(worker)])

    def test_import_retention_replay_filters_and_living_owner(self):
        self.stop()
        self.history.unlink()
        now = datetime.now()
        old = (now - timedelta(days=181)).isoformat()
        base = dict(task_id="expired", state="failed", name="测试", finished_at=old)
        records = [None, {}, base, dict(base, task_id="keep", pending_verification=True)]
        for tool, values in (("online-energy", {"nested": [{"cookies": ["synthetic-secret"]}]}),
                             ("group-upload", {"files": ["synthetic-secret"]})):
            records.append(dict(base, task_id=tool, finished_at=now.isoformat(), tool_id=tool,
                                message="token=synthetic-secret", replay=dict(tool_id=tool, action="run", values=values)))
        legacy = self.history.with_suffix(".json")
        legacy.write_text(json.dumps(records), encoding="utf-8")
        self.launch()
        result = self.call("tasks.maintenance", {"action": "auto"})
        self.assertEqual(result["last_cleanup"]["history"], 1)
        self.assertFalse(self.call("tasks.maintenance", {"action": "auto"})["cleaned"])
        report = self.call("tasks.maintenance", {"action": "export"})
        self.assertEqual(report["counts"]["pending"], 1)
        self.assertEqual(json.loads(Path(report["path"]).read_text(encoding="utf-8"))["backend"], "rust")
        tasks = self.call("tasks")
        self.assertEqual([t["id"] for t in tasks], ["keep", "online-energy", "group-upload"])
        self.assertFalse(any(t["can_retry"] for t in tasks))
        self.assertNotIn(b"synthetic-secret", self.history.read_bytes())
        self.stop()
        self.assertEqual(json.loads(legacy.read_text(encoding="utf-8")), records)
        legacy.write_text(json.dumps([dict(records[-1], task_id="new")]), encoding="utf-8")
        with closing(sqlite3.connect(self.history)) as db, db:
            for name, meta in (("live", {"tool_id": "online-energy"}), ("reused", {"owner_start": 1})):
                db.execute("INSERT INTO tasks(task_id,state,owner_pid,pending_verification,metadata) VALUES (?, 'cancelling', ?, 0, ?)",
                           (name, os.getpid(), json.dumps(meta)))
        self.launch()
        self.assertEqual([t["id"] for t in self.call("tasks")], ["keep", "online-energy", "group-upload", "reused"])
        with self.assertRaisesRegex(ValueError, "已有任务"):
            self.start()
        with self.assertRaisesRegex(ValueError, "运行"):
            self.call("prepare_update")
        with closing(sqlite3.connect(self.history)) as db:
            self.assertEqual(db.execute("SELECT state FROM tasks WHERE task_id='live'").fetchone(), ("cancelling",))

    def test_unsupported_history_does_not_start_or_replace_data(self):
        self.stop()
        with closing(sqlite3.connect(self.history)) as db, db:
            db.execute("PRAGMA user_version=77")
        self.launch()
        for operation in (self.start, lambda: self.call("tasks")):
            with self.assertRaisesRegex(ValueError, "任务历史"):
                operation()
        self.assertEqual(self.call("ping")["engine"], "rust")
        with closing(sqlite3.connect(self.history)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 77)
            self.assertEqual(db.execute("SELECT count(*) FROM tasks").fetchone()[0], 0)

    def test_adapter_keeps_verification_state_and_private_methods_are_unavailable(self):
        status = self.call("ui.credentials.cancel")
        self.assertTrue(status["retry"])
        self.assertEqual(self.call("ui.credentials.status"), status)
        self.assertEqual(len(self.call("catalog")), 16)
        self.assertEqual(self.call("ui.credentials.status"), status)
        with self.assertRaisesRegex(ValueError, "不支持"):
            self.call("__new_log")

    def test_history_and_log_boundaries_use_installed_data_root_without_python(self):
        self.stop()
        self.code_root = self.workspace
        data = self.workspace / "用户数据"
        self.environment["TOOLBOX_DATA_ROOT"] = str(data)
        legacy = data / ".toolbox/task_history.json"
        legacy.parent.mkdir(parents=True)
        log = data / "logs/runs/sample.log"
        log.parent.mkdir(parents=True)
        log.write_text("older\n" + "line\n" * 1999 + "token=synthetic-secret\n", encoding="utf-8")
        outside = self.workspace / "outside.log"
        outside.write_text("outside", encoding="utf-8")
        records = [dict(task_id=path.stem, name="fixture", state="succeeded",
                        finished_at=datetime.now().isoformat(), log_path=str(path)) for path in (log, outside)]
        legacy.write_text(json.dumps(records), encoding="utf-8")
        # This workspace deliberately has no Python adapter.
        self.launch()
        self.assertTrue(legacy.with_suffix(".sqlite3").is_file())
        self.assertEqual(len(self.call("tasks")), 2)
        lines = self.call("ui.logs.read", dict(task_id="sample"))["lines"]
        self.assertEqual(len(lines), 2000)
        self.assertNotIn("older", lines)
        self.assertNotIn("synthetic-secret", lines[-1])
        with self.assertRaisesRegex(ValueError, "工作区日志目录"):
            self.call("ui.logs.read", dict(task_id="outside"))

    def test_slow_read_does_not_block_control_and_replies_keep_their_ids(self):
        self.stop()
        self.code_root = self.workspace
        adapter = self.workspace / "desktop/python/service_compat.py"
        adapter.parent.mkdir(parents=True)
        adapter.write_text(
            'import json,sys,time\nfrom pathlib import Path\n'
            'for line in sys.stdin:\n'
            '    if Path(json.loads(line)["params"]["path"]).name == "quick.pdf":\n'
            '        print(json.dumps({"result":"quick"}),flush=True)\n'
            '        continue\n'
            '    for _ in range(200):\n'
            '        if Path("release").exists(): break\n'
            '        time.sleep(.02)\n'
            '    print(json.dumps({"result":Path("release").exists()}),flush=True)\n', encoding="utf-8")
        self.launch()
        # No filename date, so this genuinely needs the slow PDF content reader.
        (self.workspace / "input.pdf").touch()
        (self.workspace / "quick.pdf").touch()
        self.process.stdin.write('{"id":10,"method":"ui.daily.date","params":{"path":"input.pdf"}}\n'
                                 '{"id":11,"method":"ping"}\n'
                                 '{"id":12,"method":"ui.daily.date","params":{"path":"quick.pdf"}}\n')
        self.process.stdin.flush()
        replies = [json.loads(self.process.stdout.readline()) for _ in range(2)]
        (self.workspace / "release").touch()
        slow = json.loads(self.process.stdout.readline())
        results = {row["id"]: row["result"] for row in replies}
        self.assertEqual(set(results), {11, 12})
        self.assertEqual(results[11]["engine"], "rust")
        self.assertEqual(results[12], "quick")
        self.assertEqual((slow["id"], slow["result"]), (10, True))

    def test_local_reader_reuses_process_and_replaces_failed_transport(self):
        self.stop()
        self.code_root = self.workspace
        adapter = self.workspace / "desktop/python/service_compat.py"
        adapter.parent.mkdir(parents=True)
        adapter.write_text(
            'import json, os, sys\nfrom pathlib import Path\n'
            'assert "--local-read" in sys.argv\n'
            'count = 0\n'
            'for line in sys.stdin:\n'
            '    path = Path(json.loads(line)["params"]["path"])\n'
            '    count += 1\n'
            '    if path.name == "broken.pdf":\n'
            '        print("[]", flush=True)\n'
            '    else:\n'
            '        print(json.dumps({"result":[count, os.getpid()]}), flush=True)\n',
            encoding="utf-8",
        )
        self.launch()
        for name in ("input.pdf", "broken.pdf"):
            (self.workspace / name).touch()
        first, pid = self.call("ui.daily.date", dict(path="input.pdf"))
        self.assertEqual(first, 1)
        for count in range(2, 7):
            self.assertEqual(self.call("ui.daily.date", dict(path="input.pdf")), [count, pid])
        with self.assertRaisesRegex(ValueError, "本地只读进程连接中断"):
            self.call("ui.daily.date", dict(path="broken.pdf"))
        self.assertFalse(process_is_alive(pid))
        first, next_pid = self.call("ui.daily.date", dict(path="input.pdf"))
        self.assertEqual(first, 1)
        self.assertTrue(process_is_alive(next_pid))
        self.stop()
        self.assertFalse(process_is_alive(next_pid))

    def test_digest_matches_python_for_nested_unicode_values_and_exponents(self):
        self.stop()
        values = {"中文": [1.0, 1e-5, 1e18, -0.0, True, None, {"z": "a,b:c", "a": "\n"}]}
        digest = hashlib.sha256(json.dumps(["online-energy", "run", values], sort_keys=True,
                                           ensure_ascii=False).encode()).hexdigest()
        with closing(sqlite3.connect(self.history)) as db, db:
            db.execute("INSERT INTO tasks VALUES ('legacy', 'succeeded', NULL, ?, 0, ?, ?, ?)",
                       (datetime.now().isoformat(), json.dumps(dict(name="fixture")),
                        hashlib.sha256(b"request-1").hexdigest(), digest))
        self.launch()
        self.assertEqual(self.start(values=values), "legacy")

    def test_persistence_failure_prevents_worker_launch(self):
        with closing(sqlite3.connect(self.history)) as db, db:
            db.execute("CREATE TRIGGER fail BEFORE INSERT ON tasks BEGIN SELECT RAISE(ABORT, 'full'); END")
        with self.assertRaisesRegex(ValueError, "记录未能保存"):
            self.start()
        self.assertEqual(self.call("tasks"), [])
        with closing(sqlite3.connect(self.history)) as db, db:
            db.execute("DROP TRIGGER fail")
            db.execute("CREATE TRIGGER fail_run BEFORE UPDATE ON tasks WHEN new.state='running' BEGIN SELECT RAISE(ABORT, 'full'); END")
        failed = self.finish(self.start())
        self.assertEqual(failed["state"], "failed")
        self.assertIn("记录未能保存", failed["error"])
        self.assertNotIn("中文任务日志", str(self.call("events")))

    def test_history_limit_and_idempotence_outside_visible_window(self):
        self.stop()
        stamp = datetime.now().isoformat()
        values = dict(start_date="2026-10-27", end_date="2026-10-27")
        digest = hashlib.sha256(json.dumps(["online-energy", "run", values], sort_keys=True).encode()).hexdigest()
        with closing(sqlite3.connect(self.history)) as db, db:
            for index in range(55):
                db.execute("INSERT INTO tasks VALUES (?, 'succeeded', NULL, ?, 0, ?, ?, ?)",
                           (f"id-{index}", stamp, json.dumps(dict(name="fixture")),
                            hashlib.sha256(f"request-{index}".encode()).hexdigest(), digest))
        self.launch()
        self.assertEqual(len(self.call("tasks")), 50)
        self.assertEqual(self.call("tasks")[0]["id"], "id-5")
        self.assertEqual(self.start(), "id-1")
        self.assertEqual(len(self.call("tasks")), 50)
        self.assertEqual(self.finish("id-1")["state"], "succeeded")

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
        self.stop()
        self.launch()
        restored, = self.call("tasks")
        self.assertEqual(restored["result"]["outputs"], result["result"]["outputs"])
        self.assertEqual(restored["result"]["warnings"], result["result"]["warnings"])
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
        self.assertTrue(task["pending_verification"])
        self.assertFalse(task["can_retry"])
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
        self.assertFalse(self.call("cancel", {"task_id": task_id}))
        self.stop()
        self.launch()
        restored, = self.call("tasks")
        self.assertEqual(restored["state"], "cancelled")
        self.assertTrue(restored["can_retry"])
        self.assertFalse(restored["pending_verification"])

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
        with self.assertRaisesRegex(ValueError, "请先核对"):
            self.start(tool_id='private-batch-upload', values=dict(files=[str(file)]), confirmed=True)
        self.assertFalse(ready.exists())
        task_id = self.start(tool_id='private-batch-upload',
                             values=dict(files=[str(file)], batch_review="b" * 64), confirmed=True)
        snapshot = next(task for task in self.call('tasks') if task['id'] == task_id)
        self.assertFalse(snapshot['cancellable'])
        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(ready.exists())
        self.assertFalse(self.call('cancel', dict(task_id=task_id)))
        with self.assertRaisesRegex(ValueError, "不可安全中断"):
            self.call("shutdown", {"cancel": True})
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

    def test_both_backends_queue_locks_priority_and_acknowledged_preemption(self):
        from toolbox.runtime import ToolPaths
        from toolbox.service import ToolboxService

        # Only disposable local scripts. The worker cannot yield until "safe" exists.
        for backend in ("rust", "python"):
            with self.subTest(backend=backend):
                home = self.workspace / backend
                home.mkdir()
                paths = ToolPaths(self.workspace)
                for name, target in (("market", paths.market_table_update), ("energy", paths.online_energy),
                                     ("wind", paths.wind_forecast), ("urgent", paths.spot_price_update)):
                    target.parent.mkdir(exist_ok=True, parents=True)
                    target.write_text(f"""
import os, time, sys
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from toolbox_cancellation import checkpoint
home = Path({str(home)!r})
name = {name!r}
(home / name).touch()
for _ in range(1000):
    if name == "market" and Path(os.environ["TOOLBOX_TASK_CANCEL_FILE"]).with_suffix(".pause").exists():
        (home / "requested").touch()
    if name == "market" and (home / "requested").exists() and (home / "safe").exists():
        checkpoint()
        (home / "resumed").touch()
    if (home / ("release-" + name)).exists():
        break
    time.sleep(.02)
""", encoding="utf-8")
                book = home / "data.xlsx"
                book.touch()
                service = ToolboxService(self.workspace) if backend == "python" else None
                call = service.call if service else self.call

                def start(tool, action="run", **values):
                    return call("start", dict(tool_id=tool, action=action, values=values,
                                              request_id=backend + tool, confirmed=True))

                def task(key):
                    return next(t for t in call("tasks", {}) if t["id"] == key)

                def wait(predicate):
                    for _ in range(400):
                        if predicate():
                            return
                        time.sleep(.025)
                    self.fail("任务队列未到达预期状态")

                try:
                    day = "2026-10-27"
                    market = start("market-table", start_date=day, end_date=day, workbook=str(book))
                    wait(lambda: (home / "market").exists())
                    locked = start("transaction-info", end_date=day, workbook=str(home / "DATA.xlsx"))
                    self.assertIn("工作簿", task(locked)["wait_reason"])
                    blocked = start("group-upload", files=[str(book)])
                    self.assertTrue(task(blocked)["cancellable"])
                    self.assertTrue(call("cancel", {"task_id": blocked}))
                    wait(lambda: task(blocked)["state"] == "cancelled")
                    self.assertIsNone(task(blocked)["started_at"])
                    self.assertFalse(task(blocked)["pending_verification"])
                    start("online-energy", start_date=day, end_date=day)
                    start("wind-forecast", run_date=day)
                    wait(lambda: (home / "energy").exists() and (home / "wind").exists())
                    urgent = start("spot-price", "login")
                    self.assertEqual(task(urgent)["queue_position"], 2)
                    with self.assertRaises(ValueError):
                        call("task.priority", {"task_id": urgent, "priority": 2})
                    self.assertTrue(call("task.priority", {"task_id": urgent, "priority": "high"}))
                    self.assertEqual(task(urgent)["queue_position"], 1)
                    self.assertTrue(task(market)["pausing"])
                    wait(lambda: (home / "requested").exists())
                    self.assertFalse((home / "urgent").exists())
                    (home / "safe").touch()
                    wait(lambda: (home / "urgent").exists())
                    self.assertTrue(task(market)["paused"])
                    self.assertFalse((home / "resumed").exists())
                    self.assertIn("工作簿", task(locked)["wait_reason"])
                    self.assertTrue(call("cancel", {"task_id": locked}))
                    (home / "release-urgent").touch()
                    wait(lambda: (home / "resumed").exists())
                    self.assertFalse(task(market)["paused"])
                    with self.assertRaises(ValueError):
                        call("task.priority", {"task_id": market, "priority": "low"})
                finally:
                    for name in ("market", "energy", "wind", "urgent"):
                        (home / ("release-" + name)).touch()
                    if service:
                        service.registry.shutdown()
                    else:
                        self.stop()

    def test_workbook_update_accepts_cancellation_and_keeps_original(self):
        target = self.workspace / "市场表更新/update_market_table.py"
        target.parent.mkdir()
        target.write_text(
            "import os, time\nfrom pathlib import Path\n"
            "cancel = Path(os.environ['TOOLBOX_TASK_CANCEL_FILE'])\n"
            "print('准备中', flush=True)\n"
            "for _ in range(300):\n"
            "    if cancel.exists():\n"
            "        time.sleep(.4)\n"
            "        raise SystemExit(130)\n"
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
        self.assertFalse(self.call("cancel", {"task_id": task_id}))
        with closing(sqlite3.connect(self.history)) as db:
            state, owner = db.execute("SELECT state,owner_pid FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            self.assertEqual((state, owner), ("cancelling", self.process.pid))
        self.assertEqual(self.finish(task_id)["state"], "cancelled")
        states = [row["message"] for row in self.call("events")["events"] if row["kind"] == "state"]
        self.assertEqual(states, ["created", "running", "cancelling", "cancelled"])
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
