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
sys.path[:0] = [str(ROOT), str(ROOT / "core")]
from shared.common.platform import hidden_process_options, process_is_alive

SERVICE = Path(os.environ.get("TOOLBOX_SERVICE_BINARY", str(ROOT / "core/bin" / ("toolbox-service.exe" if os.name == "nt" else "toolbox-service"))))
TOOLBOX_TEST_TAGS = ("gui",)


@unittest.skipUnless(SERVICE.is_file(), "build native/price-xlsx first")
class InstalledRustTests(unittest.TestCase):
    def setUp(self):
        import tomllib
        temp = tempfile.TemporaryDirectory(prefix="原生启动 空格 ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "程序"
        self.payload = self.root / "payload"
        self.home = Path(temp.name) / "用户"
        self.home.mkdir()
        self.version = tomllib.loads((ROOT / "native/price-xlsx/Cargo.toml").read_text("utf-8"))["package"]["version"]
        self.package("v1", {"模块/tool.py": "source", "a.py": "A", "z.py": "Z"})

    def package(self, build, files):
        def write(folder, contents):
            hashes = {}
            for name, body in contents.items():
                path = self.payload / folder / name
                path.parent.mkdir(exist_ok=True, parents=True)
                path.write_bytes(body.encode())
                hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
            return hashes
        defaults = write("defaults", {"模块/config.json": "{}"})
        self.manifest = dict(version=self.version, layout=3, target="x86_64-pc-windows-msvc",
                             build=build, files=write("app", files), defaults=list(defaults), default_hashes=defaults)
        self.save_manifest()

    def save_manifest(self):
        (self.payload / "manifest.json").write_text(json.dumps(self.manifest), encoding="utf-8")

    def prepare(self, success=True):
        result = subprocess.run([SERVICE, "--prepare-workspace", self.payload, self.home],
                                env=dict(os.environ, PATH="", TOOLBOX_PYTHON="missing.exe"),
                                capture_output=True, timeout=15, **hidden_process_options())
        self.assertEqual(result.returncode, 0 if success else 2, result.stderr.decode("utf-8"))
        self.assertFalse(result.stdout)

    def test_managed_sync_and_same_timestamp_edit_backup_without_python(self):
        self.prepare()
        target = self.home / "app/模块/tool.py"
        settings = self.home / "data/模块/config.json"
        settings.write_bytes(b'{"user":true}')
        stamp = target.stat()
        target.write_bytes(b"edited")
        os.utime(target, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.prepare()
        self.assertEqual(target.read_bytes(), b"source")
        backup = list(self.home.glob("backups/source-updates/v1-local-edits-*/模块/tool.py"))
        self.assertEqual([p.read_bytes() for p in backup], [b"edited"])
        state = self.home / "state/installed.json"
        before = state.stat().st_mtime_ns
        self.prepare()
        self.assertEqual(state.stat().st_mtime_ns, before)
        self.package("v2", {"模块/tool.py": "new", "Z.py": "Z"})
        self.prepare()
        self.assertEqual((self.home / "app/Z.py").read_bytes(), b"Z")
        self.assertEqual(target.read_bytes(), b"new")
        self.assertFalse((self.home / "app/a.py").exists())
        self.assertEqual(settings.read_bytes(), b'{"user":true}')

    def test_payload_corruption_locked_target_rollback_and_retry(self):
        self.prepare()
        first, last = (self.home / "app" / name for name in ("a.py", "z.py"))
        self.package("v2", {"a.py": "1", "z.py": "2"})
        source = self.payload / "app/z.py"
        source.write_bytes(b"bad")
        self.prepare(False)
        self.assertEqual(first.read_bytes(), b"A")
        source.write_bytes(b"2")
        with last.open("rb"):
            self.prepare(False)
        self.assertEqual(first.read_bytes(), b"A")
        self.assertEqual(last.read_bytes(), b"Z")
        self.assertEqual(json.loads((self.home / "state/installed.json").read_bytes())["build"], "v1")
        self.prepare()
        self.assertEqual([first.read_bytes(), last.read_bytes()], [b"1", b"2"])

    def test_recovers_legacy_journal_and_rewrites_only_internal_paths(self):
        old = self.home / "workspace"
        previous = old / ".toolbox/desktop/installed.json"
        previous.parent.mkdir(parents=True)
        previous.write_text(json.dumps(dict(files={"模块/tool.py": self.manifest["files"]["模块/tool.py"]})))
        moved = self.home / "app/模块/tool.py"
        moved.parent.mkdir(parents=True)
        moved.write_bytes(b"source")
        pending = self.home / "state/layout-pending.json"
        pending.parent.mkdir()
        pending.write_text(json.dumps(dict(moves=[["workspace/模块/tool.py", "app/模块/tool.py"]])))
        config = old / "模块/config.json"
        config.parent.mkdir()
        external = str(self.home / "workspace-other/模块/输出")
        raw = json.dumps(dict(items=[str(old / "测试样例/目录"), str(self.root), str(old / "模块/输出"),
                                     str(self.home / "WORKSPACE/模块/TOOL.py"), external]))
        config.write_text(raw)
        profile = old / "模块/.browser-profile/config.json"
        profile.parent.mkdir()
        profile.write_bytes(b"ignored")
        self.prepare()
        self.assertFalse(pending.exists())
        self.assertFalse(old.exists())
        self.assertEqual((self.home / "data/模块/.browser-profile/config.json").read_bytes(), b"ignored")
        self.assertEqual(json.loads((self.home / "data/模块/config.json").read_bytes())["items"],
                         [str(self.home / "samples/目录"), str(self.root), str(self.home / "data/模块/输出"),
                          str(self.home / "app/模块/TOOL.py"), external])
        self.assertEqual((self.home / "backups/layout-v1-configs/data/模块/config.json").read_text(), raw)

    def test_migration_conflict_and_broken_config_preserve_originals(self):
        old = self.home / "workspace"
        previous = old / ".toolbox/desktop/installed.json"
        previous.parent.mkdir(parents=True)
        previous.write_bytes(b'{"files":{}}')
        source, target = old / "config.json", self.home / "data/config.json"
        source.write_bytes(b"broken")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"user")
        self.prepare(False)
        self.assertEqual(target.read_bytes(), b"user")
        target.unlink()
        self.prepare(False)
        self.assertEqual(source.read_bytes(), b"broken")
        self.assertTrue(previous.exists())
        self.assertFalse((self.home / "state/layout.json").exists())
        self.assertFalse((self.home / "state/layout-pending.json").exists())

    def test_rejects_traversal_junction_and_windows_aliases(self):
        app = self.home / "app"
        app.mkdir()
        outside = self.root / "unmanaged"
        outside.mkdir()
        subprocess.run(["cmd.exe", "/c", "mklink", "/J", app / "escape", outside],
                       capture_output=True, check=True, **hidden_process_options())
        for bad in ["../escape", "escape/file", "A.PY", "con.txt", "module./file", "hidden:stream"]:
            with self.subTest(bad=bad):
                self.manifest["files"][bad] = self.manifest["files"]["a.py"]
                self.save_manifest()
                self.prepare(False)
                del self.manifest["files"][bad]
        self.assertFalse(list(outside.iterdir()))
        self.assertFalse((self.home / "state/installed.json").exists())

    def test_native_install_worker_cancel_and_eof_without_live_network(self):
        import socket
        for name in ("electricity-toolbox.exe", "uninstall.exe"):
            (self.root / name).write_bytes(b"fixture")
        for cancel in (True, False):
            with self.subTest(cancel=cancel), socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                sock.listen()
                sock.settimeout(10)
                proxy = f"http://127.0.0.1:{sock.getsockname()[1]}"
                env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR"}}
                env.update(HTTPS_PROXY=proxy, HTTP_PROXY=proxy, ALL_PROXY=proxy, NO_PROXY="",
                           TOOLBOX_HOST_PID=str(os.getpid()), TOOLBOX_APP_HOME=str(self.home),
                           TOOLBOX_INSTALL_ROOT=str(self.root), TOOLBOX_INSTALLED="1", TEMP=str(self.root.parent),
                           TMP=str(self.root.parent))
                with subprocess.Popen([SERVICE, "--windows-update-install", "v999.0"], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                                      **hidden_process_options()) as child:
                    try:
                        conn, _ = sock.accept()
                        with conn:
                            conn.settimeout(5)
                            self.assertTrue(conn.recv(2048).startswith(b"CONNECT api.github.com:443 "))
                            if cancel:
                                child.stdin.write(b'{"kind":"cancel"}\n')
                                child.stdin.flush()
                            else:
                                child.stdin.close()
                            child.wait(timeout=6)
                            self.assertEqual(conn.recv(1), b"")
                        self.assertEqual([json.loads(line)["kind"] for line in child.stdout], ["progress", "cancelled"])
                        self.assertEqual(child.returncode, 0)
                    finally:
                        if child.poll() is None:
                            child.kill()
                            child.wait(timeout=5)
                self.assertFalse(list(self.root.parent.glob("ElectricityToolboxWindowsUpdate-*")))


@unittest.skipUnless(SERVICE.is_file(), "build native/price-xlsx first (Rust task service)")
class RustServiceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="rust-service-中文 ")
        self.workspace = Path(self.directory.name)
        self.script = self.workspace / "modules/collectors/online_energy/export_online_energy.py"
        self.script.parent.mkdir(parents=True, exist_ok=True)
        self.script.write_text('print("中文任务日志",flush=True)\n', encoding="utf-8")
        environment = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
                       "TOOLBOX_DATA_ROOT": str(self.workspace), "TOOLBOX_CODE_ROOT": str(self.workspace)}
        if self._testMethodName == 'test_wps_login_browser_survives_with_empty_path':
            environment['PATH'] = ''
        code_root = ROOT
        if self._testMethodName.startswith("test_wps_"):
            code_root = self.workspace
            for directory in ("desktop/python", "core/toolbox", "shared"):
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

    def test_update_rpc_is_native_and_releases_invalid_check(self):
        self.stop()
        self.environment['TOOLBOX_APP_VERSION'] = 'bad-version'
        self.interpreter = str(self.workspace / 'missing-python.exe')
        self.launch()
        self.assertEqual(self.call('updates.status'), dict(checking=False, error=None, release=None))
        for method in ('updates.check', 'check_updates'):
            self.assertTrue(self.call(method))
            self.assertEqual(self.call('ping')['engine'], 'rust')
            deadline = time.monotonic() + 4
            while (status := self.call('updates.status'))['checking']:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.02)
            self.assertIsNone(status['release'])
            self.assertIn('版本号无效', status['error'])

    def test_gpui_cancels_stalled_native_download_and_reaps_the_child(self):
        import socket
        # The local proxy accepts CONNECT but never opens a tunnel or sends a response.
        app = self.workspace / "app"
        service = app / "core/bin/toolbox-service.exe"
        service.parent.mkdir(parents=True)
        shutil.copyfile(SERVICE, service)
        worker = app / "desktop/python/gpui_update.py"
        worker.parent.mkdir(parents=True)
        for name in ("gpui_update", "windows_update", "windows_delta", "github_update", "delta_update"):
            shutil.copyfile(ROOT / f"desktop/python/{name}.py", worker.with_name(f"{name}.py"))
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(12)
            proxy = f"http://127.0.0.1:{listener.getsockname()[1]}"
            env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR", "PATH"}}
            env.update(HTTPS_PROXY=proxy, ALL_PROXY=proxy, HTTP_PROXY=proxy, NO_PROXY="",
                       TOOLBOX_APP_HOME=str(self.workspace), TOOLBOX_INSTALL_ROOT=str(self.workspace),
                       TOOLBOX_INSTALLED="1", TOOLBOX_APP_VERSION="1.0",
                       TEMP=str(self.workspace), TMP=str(self.workspace), TMPDIR=str(self.workspace))
            with subprocess.Popen([sys.executable, "-I", "-B", "-u", "-X", "utf8", worker,
                                   "install", "v999.0"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, env=env, **hidden_process_options()) as process:
                try:
                    conn, _ = listener.accept()
                    with conn:
                        conn.settimeout(4)
                        self.assertTrue(conn.recv(2048).startswith(b"CONNECT api.github.com:443 "))
                        process.stdin.write(b'{"kind":"cancel"}\n')
                        process.stdin.flush()
                        process.wait(timeout=6)
                        self.assertEqual(conn.recv(1), b"")
                    messages = [json.loads(line)["kind"] for line in process.stdout]
                    self.assertEqual(messages, ["progress", "cancelled"])
                    self.assertEqual(process.returncode, 0)
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=5)
        self.assertFalse(list(self.workspace.glob("ElectricityToolboxWindowsUpdate-*")))

    def test_native_recovery_reports_once_and_rejects_foreign_download_directory(self):
        env = dict(self.environment, TOOLBOX_APP_HOME=str(self.workspace),
                   TOOLBOX_INSTALL_ROOT=str(self.workspace), TOOLBOX_INSTALLED='1')
        state = self.workspace / 'state/windows-update.json'
        state.parent.mkdir(exist_ok=True)
        state.write_text(json.dumps(dict(state='failed', version='999.0', error='fixture failure')))
        for message in ('fixture failure', None):
            process = subprocess.run([SERVICE, '--windows-update-status'], env=env, input=b'',
                                     capture_output=True, timeout=10, check=True, **hidden_process_options())
            self.assertEqual(json.loads(process.stdout), dict(kind='recovery', error=message))
        result = subprocess.run([SERVICE, '--windows-update-download', 'v999.0', self.workspace, 'auto'],
                                env=env, capture_output=True, input=b'', timeout=10, **hidden_process_options())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('目录', json.loads(result.stdout)['message'])
        self.assertTrue(state.is_file())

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


    def native_only(self):
        """Restart without a Python executable and with isolated user & data paths."""
        from unittest.mock import patch
        from desktop.python.service_compat import adapter
        self.stop()
        self.code_root = self.workspace
        self.interpreter = str(self.workspace / "missing-python.exe")
        self.home = self.workspace / "用户"
        self.data = self.workspace / "应用数据"
        self.downloads = self.home / "Downloads"
        self.downloads.mkdir(parents=True)
        self.data.mkdir()
        overrides = dict(USERPROFILE=str(self.home), TOOLBOX_DATA_ROOT=str(self.data),
                         TOOLBOX_CODE_ROOT=str(self.workspace), TOOLBOX_APP_VERSION="1.2.3")
        self.environment.update(overrides)
        env = patch.dict(os.environ, overrides)
        env.start()
        self.addCleanup(env.stop)
        self.oracle = adapter(self.workspace)
        self.addCleanup(self.oracle.registry.shutdown)
        self.launch()

    def compare_desktop(self, method, **params):
        expected = self.oracle.call(method, params)
        actual = self.call(method, params)
        self.assertEqual(actual, expected, (method, params.get("tool_id")))
        return actual

    def test_native_catalog_and_first_screen_without_interpreter(self):
        self.native_only()
        annual = self.home / "Desktop/日常工作"
        annual.mkdir(parents=True)
        year = datetime.now().year
        for name in [f"交易系统信息收集{year}0901", f"交易系统信息收集{year}1031",
                     f"{year}年现货价格分析（{year}.9.8更新）-归湖",
                     f"{year}年现货价格分析（{year}.10.5更新）-归湖",
                     f"现货统调市场出清、结算数据{year-1}"]:
            (annual / (name + ".xlsx")).touch()
        for module, data in [("modules/analysis/guangdong_price", dict(masterWorkbook="输入/自选总表.xlsx")),
                             ("modules/collectors/wind_forecast", dict(outputDir="截图")),
                             ("modules/collectors/online_energy", dict(outputDir=str(self.workspace / "导出")))]:
            path = self.data / module / "config.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(len(self.compare_desktop("catalog")), 17)
        self.compare_desktop("ui.bootstrap")
        self.compare_desktop("online_energy.settings")
        for tool in ("online-energy", "wind-forecast", "market-report", "report"):
            self.compare_desktop("ui.output.directory", tool_id=tool)
        self.compare_desktop("wps.get")
        self.compare_desktop("ui.date.normalize", value="２０２４年２月２９日")
        self.compare_desktop("ui.date.normalize", value=20240229)
        self.assertEqual(self.call("tasks"), [])
        self.assertEqual(self.call("events")["events"], [])
        self.assertFalse((self.workspace / "core/file_dialog_settings.json").exists())
        self.assertEqual(self.call("health.startup")["version"], "1.2.3")

    def test_native_preferences_wps_and_restart_without_interpreter(self):
        self.native_only()
        settings = self.data / "core/file_dialog_settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text("broken", encoding="utf-8")
        self.call("ui.navigation.save", dict(tool_id="report"))
        with self.assertRaisesRegex(ValueError, "未知工具"):
            self.call("ui.navigation.save", dict(tool_id="../x"))
        remember = lambda **params: self.call("ui.dialog.remember", params)
        source = str(self.downloads / "运行日报2026（01.02）.pdf")
        remember(key="daily-pdf-parser.output_path", path=str(self.home / "stale.xlsx"))
        remember(key="daily-pdf-parser.pdf_path", path=source)
        remember(key="private-batch-upload.files", path=str(self.downloads / "private.xlsx"))
        remember(key="trade-analysis.files", paths=[str(self.home / "A.xlsx"), str(self.home / "B.xlsx")])
        saved = json.loads(settings.read_text(encoding="utf-8"))
        self.assertNotIn("private-batch-upload.files", saved["last_files"])
        self.assertEqual(saved["last_files"]["daily-pdf-parser.output_path"], [])
        self.compare_desktop("ui.dialog.directory", key="daily-pdf-parser.pdf_path", current=str(self.home))
        self.compare_desktop("ui.daily.output", path=source)
        region = dict(source_sheet="甲", source_start="$A$1", source_end="B2",
                      target_sheet="乙", target_start="XFD1048576", target_end="A1")
        self.compare_desktop("ui.wps.region.validate", **region)
        self.compare_desktop("ui.wps.region.validate", **dict(region, source_end="XFE1", target_sheet=""))
        config = dict(configs=[dict(local_file="测试.xlsx", regions=[region])],
                      document_titles={" key ": " title "}, recent_urls=[" item ", None], browser_mode="retired")
        self.call("wps.save", dict(config=config))
        with self.assertRaisesRegex(ValueError, "配置格式无效"):
            self.call("wps.save", dict(config={}))
        self.stop()
        self.launch()
        self.compare_desktop("wps.get")
        boot = self.compare_desktop("ui.bootstrap")
        self.assertEqual(boot["last_tool"], "report")
        self.assertTrue(boot["initial"]["daily-pdf-parser"]["output_path"].endswith("20260102.xlsx"))
        self.assertFalse(list(self.data.rglob("*.tmp")))

    def test_native_file_matching_calendar_and_rescan(self):
        self.native_only()
        for name in ["出清情况2026.1.1.xlsx", "出清情况2026.1.10.xlsx",
                     "出清情况2025年12月31日.xlsx", "出清情况20251230.xlsx",
                     "出清情况20250229.xlsx", "~$出清情况2026.01.01.xlsx"]:
            (self.downloads / name).touch()
        today = datetime.now().date()
        for offset in [0, 2]:
            (self.downloads / f"出清情况{today - timedelta(days=offset)}.xlsx").touch()
        self.compare_desktop("ui.trade.match")
        self.compare_desktop("auto_match", tool_id="trade-analysis")
        match = self.compare_desktop("ui.report.match", report_date="２０２６年１月１日",
                                     paths={"online_workbook": "出清情况2026.1.10.xlsx"})
        self.assertEqual(len(match["matched"]), 3)
        latest = self.downloads / "更新出清情况20260101.xlsx"
        latest.touch()
        os.utime(latest, (time.time()+10, time.time()+10))
        self.assertEqual(self.compare_desktop("auto_match", tool_id="report", report_date="20260101")
                         ["day_ahead_workbook"], str(latest))
        self.compare_desktop("ui.daily.context", date="2026-1-1", files={"d": str(latest)})
        with self.assertRaisesRegex(ValueError, "文件名日期应为"):
            self.call("ui.daily.context", dict(date="2026-1-1", files={"d2": str(latest)}))
        folder = self.workspace / "modules/upload/group_upload"
        (folder / "templates").mkdir(parents=True)
        (folder / "templates/provincial_data_template.xlsx").touch()
        energy = folder / f"能销{today - timedelta(days=2)}.xls"
        energy.touch()
        self.compare_desktop("auto_match", tool_id="group-upload")
        identified = self.call("ui.group.inspect", dict(files=[str(energy)]))
        self.assertEqual(identified["files"], [str(energy.resolve())])
        self.assertEqual(identified["_selection"], f"省内数据：provincial_data_template.xlsx\n能销数据：{energy.name}")
        self.assertEqual(self.call("ui.bootstrap")["initial"]["group-upload"], identified)

    def test_native_preflight_compatibility_and_rejection_before_admission(self):
        self.native_only()
        xlsx = self.downloads / "归湖.xlsx"
        xlsx.touch()
        pdf = self.downloads / "2026（02.01）.pdf"
        pdf.touch()
        Path(self.call("ui.daily.output", dict(path=str(pdf)))).touch()
        path = str(xlsx)
        cases = [
            ("online-energy", "run", dict(start_date="2024/02/29", end_date="20240301")),
            ("wind-forecast", "run", dict(run_date="２０２４年２月２９日")),
            ("market-table", "preview", dict(workbook=path, run_date="20260101")),
            ("transaction-info", "run", dict(workbook=path)),
            ("spot-price", "run", dict(guihu_selected=True, guihu_workbook=path)),
            ("power-benefit", "preview", dict(guihu_selected=True, guihu_workbook=path)),
            ("guangdong-price", "predict", dict(forecast_days="3.0", training_months="2")),
            ("trade-analysis", "run", dict(files=[path])),
            ("section-analysis", "run", dict(files=[path], topology_path=path)),
            ("report", "run", dict(generate_word=False)),
            ("market-report", "run", dict(day_report=path, previous_report=path, d2_report=path,
                                           report_date="2026.1.1")),
            ("market-report", "run", dict(day_report=path, previous_report=path, d2_report=path,
                                           report_date="2026.1.1", reuse_preview=True)),
            ("market-report", "login", dict(reuse_preview=True)),
            ("summary-upload", "run", dict(input_dir=str(self.home), mode="summary")),
            ("daily-pdf-parser", "run", dict(pdf_path=str(pdf), mode="parse")),
            ("group-upload", "run", dict(files=[path])),
            ("wps-writer", "preview", dict(config="{}", selected_indexes="1,2")),
            ("private-batch-upload", "run", dict(files=[])),
        ]
        for tool, action, values in cases:
            with self.subTest(tool=tool):
                params = dict(tool_id=tool, action=action, values=values)
                self.compare_desktop("ui.requires_credentials", **params)
                result = self.compare_desktop("prepare_task", field_feedback=True, **params)
                self.assertEqual("field_error" in result, tool == "private-batch-upload")
        other = self.home / "归湖.xlsx"
        other.touch()
        invalid = [
            ("online-energy", "run", dict(start_date="2025-02-29")),
            ("online-energy", "run", dict(start_date="20260101", end_date="20251231")),
            ("online-energy", "run", dict(extra=True)),
            ("market-table", "preview", dict(run_date="20260101", start_date="")),
            ("market-table", "run", dict(overwrite=1)),
            ("spot-price", "run", dict(tuolian_selected=True, tuolian_workbook=path)),
            ("section-analysis", "run", dict(files=[path], topology_path=path, threshold="NaN")),
            ("trade-analysis", "run", dict(files=[path, str(other)])),
            ("guangdong-price", "predict", dict(forecast_days="15.1")),
            ("summary-upload", "run", dict(input_dir=str(self.home), mode="both")),
            ("private-batch-upload", "run", dict(batch_review="X"*64)),
            ("wps-writer", "run", dict(selected_indexes="1,1")),
            ("wps-writer", "execute", {}),
        ]
        for index, (tool, action, values) in enumerate(invalid):
            with self.subTest(tool=tool, index=index):
                params = dict(tool_id=tool, action=action, values=values)
                err = self.compare_desktop("prepare_task", field_feedback=True, **params)
                self.assertIn("field_error", err)
                with self.assertRaises(ValueError) as caught:
                    self.call("start", dict(params, confirmed=True, request_id=f"invalid-{index}"))
                self.assertEqual(str(caught.exception), err["field_error"]["message"])
        with self.assertRaisesRegex(ValueError, "请先确认"):
            self.start(tool_id="group-upload", values=dict(files=[path]))
        self.assertEqual(self.call("tasks"), [])
        self.assertFalse((self.data / "logs/runs").exists())

    def test_special_preflight_keeps_batch_review_and_rechecks_changed_input(self):
        from toolbox.runtime import ToolPaths
        uploader = ToolPaths(self.workspace).private_uploader
        uploader.parent.mkdir(parents=True)
        uploader.write_text("""
if (!process.argv.includes('--review-only')) process.exit(99);
console.log(JSON.stringify({token:'b'.repeat(64), count:1, previous:[1], changed:[1], invalid:[]}));
""", encoding="utf-8")
        source = self.workspace / "sample,one.csv"
        source.touch()
        params = dict(tool_id="private-batch-upload", field_feedback=True,
                      values=dict(files=[str(source)], verify=False))
        review = self.call("prepare_task", params)
        self.assertIn("内容已变更", review["confirmation"])
        self.assertEqual(review["values"]["batch_review"], "b" * 64)
        self.assertNotIn("verify", review["values"])
        with self.assertRaisesRegex(ValueError, "请先确认"):
            self.start(tool_id=params["tool_id"], values=review["values"])
        prepared = self.call("prepare_task", dict(tool_id="trade-analysis", values=dict(files=[str(source)])))
        source.unlink()
        with self.assertRaisesRegex(ValueError, "文件或目录不存在"):
            self.start(tool_id="trade-analysis", values=prepared["values"], confirmed=True)
        self.assertEqual(self.call("tasks"), [])

    def test_legacy_wps_config_read_only_and_write_confirmation(self):
        path = self.workspace / "modules/upload/wps_writer/wps_excel_to_kdocs_config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        legacy = dict(excel_path="source.xlsx", kdocs_url="https://example.invalid/sheet",
                      mappings=[dict(source_sheet="来源", source_range="A1:B2",
                                     target_sheet="目标", target_start="C2")])
        original = json.dumps(legacy).encode("utf-8")
        path.write_bytes(original)
        normalized = self.call("wps.get")
        self.assertEqual(path.read_bytes(), original)
        params = dict(tool_id="wps-writer", values=dict(config=json.dumps(normalized)))
        review = self.call("prepare_task", params)
        self.assertIn("目标!C2:D3", review["confirmation"])
        with self.assertRaisesRegex(ValueError, "请先确认"):
            self.start(**params)
        self.assertEqual(self.call("tasks"), [])

    def test_native_sheet_names_read_only_preserve_order_and_hidden_sheets(self):
        from openpyxl import Workbook
        from openpyxl.chart import BarChart, Reference
        self.native_only()
        book = Workbook()
        sheet = book.active
        sheet.title = "收益 & 报价"
        sheet.append([12.5])
        sheet["A1"].number_format = "0.00"
        book.create_sheet("隐蔽").sheet_state = "veryHidden"
        chart = BarChart()
        chart.add_data(Reference(sheet, min_col=1, min_row=1, max_row=1))
        book.create_chartsheet("图表").add_chart(chart)
        book.create_sheet("终表")
        path = self.home / "只读样本.XLSX"
        book.save(path)
        book.close()
        original = path.read_bytes()
        names = self.compare_desktop("ui.local.sheets", path=str(path))
        self.assertEqual(names, ["收益 & 报价", "隐蔽", "图表", "终表"])
        self.assertEqual(self.call("ui.local.sheets", dict(path="~/只读样本.XLSX")), names)
        self.assertEqual(path.read_bytes(), original)
        path.rename(path.with_suffix(".xlsm"))
        for name in ("缺失.xlsx", "坏文件.xlsx", "旧文件.xls"):
            if not name.startswith("缺失"):
                (self.home / name).write_bytes(b"invalid")
            with self.assertRaisesRegex(ValueError, "工作簿"):
                self.call("ui.local.sheets", dict(path=str(self.home / name)))
        self.assertEqual(self.call("ui.local.sheets", dict(path=str(path.with_suffix(".xlsm")))), names)

    def test_native_report_dates_precedence_epoch_and_filename(self):
        from openpyxl import Workbook
        from openpyxl.utils.datetime import CALENDAR_MAC_1904
        self.environment["TOOLBOX_XLSX_BACKEND"] = "auto"
        self.native_only()
        path = self.downloads / "分公司2025.1.2.xlsx"
        book = Workbook()
        book.epoch = CALENDAR_MAC_1904
        sheet = book.active
        sheet.title = "新快报"
        sheet["A6"] = datetime(2024, 2, 29, 12)
        sheet["A2"] = "2026/1/2"
        sheet["A7"] = "2026.01.03"
        book.create_sheet("新")["A6"] = "2020.1.1"
        for key, expected in (("A6", "2024-02-29"), ("A2", "2026-01-02"),
                              ("A7", "2026-01-03"), (None, "2025-01-02")):
            book.save(path)
            before = path.read_bytes()
            self.assertEqual(self.compare_desktop("ui.market.report_date", path=str(path)), expected)
            self.assertEqual(path.read_bytes(), before)
            if key:
                sheet[key] = "2026.02.30"
        book.close()
        plain = path.with_name("无日期.xlsx")
        path.rename(plain)
        with self.assertRaisesRegex(ValueError, "无法从“新快报”工作表识别报告日期"):
            self.call("ui.market.report_date", dict(path=str(plain)))
        with self.assertRaisesRegex(ValueError, "请选择|请先选择"):
            self.call("ui.market.report_date", dict(path=" "))

    def test_native_current_report_alias_and_market_preflight(self):
        from openpyxl import Workbook
        self.environment["TOOLBOX_XLSX_BACKEND"] = "auto"
        self.native_only()
        path = self.home / "本日.xlsx"
        book = Workbook()
        sheet = book.active
        sheet.title = "新"
        sheet["A4"], sheet["A6"] = "一、日前市场简析", "2026-01-01"
        sheet["A75"], sheet["Q100"] = "实时市场简析", "列"
        book.save(path)
        book.close()
        self.assertEqual(self.compare_desktop("ui.market.report_date", path=str(path)), "2026-01-01")
        values = dict(day_report=str(path), previous_report=str(path), d2_report=str(path),
                      manual_market=json.dumps(dict(report_date="2026-01-01", day_ahead=dict(load=dict(value=123)))))
        request = dict(tool_id="market-report", action="run", values=values)
        self.assertEqual(self.compare_desktop("prepare_task", **request)["values"]["report_date"], "2026-01-01")
        values["manual_market"] = json.dumps(dict(report_date="2025-12-31"))
        with self.assertRaisesRegex(ValueError, "日期与当前报告日期不一致"):
            self.call("prepare_task", request)
        self.assertEqual(self.call("tasks"), [])

    def test_native_workbook_cache_refreshes_after_same_size_same_mtime_edit(self):
        from openpyxl import Workbook
        from io import BytesIO
        from zipfile import ZipFile, ZIP_STORED
        self.environment["TOOLBOX_XLSX_BACKEND"] = "auto"
        self.native_only()
        path = self.home / "覆盖.xlsx"
        def replace(day):
            book = Workbook()
            book.active.title = "新快报"
            book.active["A6"] = f"2026-03-{day}"
            book.create_sheet(f"数据{day}")
            buffer = BytesIO()
            book.save(buffer)
            book.close()
            with ZipFile(buffer) as src, ZipFile(path, "w", ZIP_STORED) as dst:
                for name in src.namelist():
                    dst.writestr(name, src.read(name))
        replace(11)
        stamp = path.stat()
        for day in (11, 12):
            if day == 12:
                replace(day)
                os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                self.assertEqual(path.stat().st_size, stamp.st_size)
            for _ in range(2):
                self.assertEqual(self.call("ui.market.report_date", dict(path=str(path))), f"2026-03-{day}")
                self.assertEqual(self.call("ui.local.sheets", dict(path=str(path))), ["新快报", f"数据{day}"])
        path.unlink()
        with self.assertRaisesRegex(ValueError, "不存在"):
            self.call("ui.market.report_date", dict(path=str(path)))

    def test_report_date_legacy_selection_retains_python_parser(self):
        from openpyxl import Workbook
        self.stop()
        self.environment["TOOLBOX_XLSX_BACKEND"] = "auto"
        self.launch()
        book = Workbook()
        for i, title in enumerate(("快报 (10)", "快报 (2)")):
            sheet = book.active if i == 0 else book.create_sheet()
            sheet.title = title
            sheet["A4"], sheet["A6"] = "日前简析", f"2026/03/{11+i}"
            sheet["A75"], sheet["Q100"] = "实时市场简析", "列"
        path = self.workspace / "旧表.xlsx"
        book.save(path)
        book.close()
        self.assertEqual(self.call("ui.market.report_date", dict(path=str(path))), "2026-03-11")
        self.stop()
        self.environment["TOOLBOX_XLSX_BACKEND"] = "rust"
        self.launch()
        with self.assertRaisesRegex(ValueError, "无法识别此工作簿模板"):
            self.call("ui.market.report_date", dict(path=str(path)))

    def test_native_pdf_dates_and_market_editor_without_interpreter(self):
        self.native_only()
        for name, expected in (("日报2024（02.29）.PDF", "2024-02-29"),
                               ("2026(02.29).pdf", ""), ("2025(11.02).txt", "")):
            path = self.downloads / name
            self.assertEqual(self.call("ui.daily.date", dict(path=str(path))), "")
            path.touch()
            self.assertEqual(self.call("ui.daily.date", dict(path=str(path))), expected)
        self.compare_desktop("ui.market.fields")
        data = dict(day_ahead=dict(load=dict(value=100, comparison=95)),
                    realtime=dict(price=dict(value=-1, comparison=0)))
        result = self.compare_desktop("ui.market.preview", date="2026年2月3日", data=data)
        self.assertEqual(result["data"]["report_date"], "2026-02-03")
        for bad in (dict(report_date="2026-02-02"), dict(day_ahead=dict(coal=dict(value=1.5)))):
            with self.assertRaises(ValueError):
                self.call("ui.market.preview", dict(date="2026-02-03", data=bad))

    def test_native_diagnostic_paths_match_python_and_clean_up_probes(self):
        self.native_only()
        target = self.home / "~$锁定 工作簿.xlsx"
        for state in ("missing", "file", "readonly", "directory"):
            if state == "file":
                target.write_bytes(b"unchanged")
            elif state == "readonly":
                target.chmod(0o444)
            elif state == "directory":
                target.chmod(0o666)
                self.assertEqual(target.read_bytes(), b"unchanged")
                target = self.home
            params = dict(path=str(target))
            expected = self.oracle.call("ui.diagnostics", params)
            actual = self.call("ui.diagnostics", params)
            for obj in (actual, expected):
                self.assertRegex(obj.pop("time"), r"^\d\d:\d\d$")
                obj["summary"] = obj["summary"].splitlines()[1:]
            self.assertEqual(actual, expected)
            self.assertFalse(list(self.home.glob(".toolbox-write-probe-*")))

    def test_native_diagnostics_missing_interpreter_and_portable_environment(self):
        self.native_only()
        self.stop()
        self.environment.update(TOOLBOX_PORTABLE="1", PLAYWRIGHT_BROWSERS_PATH=str(self.home),
                                TOOLBOX_NATIVE_BINARY=str(self.home / "missing.exe"),
                                TOOLBOX_NODE=str(self.home / "node.exe"))
        (self.home / "node.exe").touch()
        self.launch()
        report = self.call("ui.diagnostics")
        self.assertEqual(report["issues"][0]["name"], "Python")
        self.assertEqual(report["errors"], 18)  # Python and 17 missing tools
        self.assertTrue(all(x["status"] == "error" for x in report["issues"][:18]))
        self.assertIn("便携版内置无头浏览器缺失", report["summary"])
        self.assertIn("Rust 业务后端", [x["name"] for x in report["issues"][18:]])
        self.assertFalse(self.call("diagnostics")["ok"])
        full_browser = self.home / "chromium-1/chrome-win64/chrome.exe"
        full_browser.parent.mkdir(parents=True)
        full_browser.touch()
        self.assertIn("便携版内置无头浏览器缺失", self.call("ui.diagnostics")["summary"])
        browser = self.home / "chromium_headless_shell-1/chrome-win/headless_shell.exe"
        browser.parent.mkdir(parents=True)
        browser.touch()
        self.assertIn("后台引擎", self.call("ui.diagnostics")["summary"])
        self.assertFalse(list(self.workspace.glob(".toolbox-write-probe-*")))

    def test_native_environment_matches_python_with_runtime_present(self):
        from desktop.python.service_compat import adapter
        oracle = adapter(self.workspace)
        self.addCleanup(oracle.registry.shutdown)
        expected = oracle.call("ui.diagnostics", {})
        actual = self.call("ui.diagnostics")
        self.assertEqual(actual["issues"], expected["issues"])
        self.assertIn(f"✓ [运行环境] Python：{sys.version.split()[0]}", actual["summary"])
        def stable_lines(report):
            # Windows 路径大小写不敏感：shutil.which 按 PATHEXT 拼出大写 .EXE，原生实现保留小写 .exe。
            return [line.replace(".EXE", ".exe") for line in report["summary"].splitlines()[1:]
                    if "可用磁盘空间" not in line]
        self.assertEqual(stable_lines(actual), stable_lines(expected))

    def test_native_wps_legacy_grouping_and_invalid_ranges_preserve_source(self):
        self.native_only()
        path = self.data / "modules/upload/wps_writer/wps_excel_to_kdocs_config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        mapping = dict(source_sheet="来源", source_range="$a$1:b2", target_sheet="目标", target_start="Z9")
        legacy = dict(excel_path="中文.xlsx", mappings=[
            mapping, dict(mapping, local_file="乙.xlsx", source_range="C3"),
            dict(mapping, source_range="A2:B4", target_start="AA100"),
            dict(mapping, source_type="kdocs", source_url="https://example.invalid/doc")])
        original = json.dumps(legacy).encode()
        path.write_bytes(original)
        result = self.compare_desktop("wps.get")
        self.assertEqual([len(d["regions"]) for d in result["configs"]], [2, 1, 1])
        self.assertEqual(result["configs"][0]["regions"][0]["target_end"], "AA10")
        self.assertEqual(path.read_bytes(), original)
        for invalid in ("B2:A1", "A0", "?", "A1:ZZZ9"):
            invalid_bytes = json.dumps(dict(mappings=[dict(mapping, source_range=invalid)])).encode()
            path.write_bytes(invalid_bytes)
            with self.assertRaises(ValueError):
                self.call("wps.get")
            self.assertEqual(path.read_bytes(), invalid_bytes)

    def test_native_wps_transfer_strips_locations_and_requires_overwrite(self):
        from shared.wps.config import build_config_export, runtime_config_from_export_payload
        self.native_only()
        path = self.home / "模板.json"
        doc = dict(name="模板", local_file="private.xlsx", source_type="kdocs", source_url="source",
                   kdocs_url="destination", regions=[dict(source_sheet="源", target_sheet="目标")])
        config = dict(configs=[doc], recent_urls=["private"], document_titles={"private": "book"})
        params = dict(path=str(path), config=config)
        self.assertTrue(self.call("wps.export", params))
        actual = json.loads(path.read_bytes())
        expected = build_config_export(config, exported_at=actual["exported_at"])
        self.assertEqual(actual, expected)
        actual.update(config)
        path.write_text(json.dumps(actual), encoding="utf-8-sig")
        self.assertEqual(self.call("wps.import", dict(path=str(path))), runtime_config_from_export_payload(actual))
        before = path.read_bytes()
        with self.assertRaisesRegex(ValueError, "已存在"):
            self.call("wps.export", params)
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(self.call("wps.export", dict(params, overwrite=True)))
        self.assertEqual(self.call("wps.import", dict(path=str(path))), runtime_config_from_export_payload(expected))
        for bad in ([], {}, dict(expected, version=2), dict(expected, configs=[])):
            path.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(ValueError):
                self.call("wps.import", dict(path=str(path)))

    def test_native_wps_status_requires_online_verification_for_existing_auth_state_or_cdp(self):
        self.native_only()
        def status(mode):
            return self.call("ui.wps.login_status", dict(config=json.dumps(dict(browser_mode=mode))))
        (self.data / "modules/collectors/online_energy/.browser-profile").mkdir(parents=True)
        (self.data / "modules/upload/wps_writer/wps-browser-profile").mkdir(parents=True)
        self.assertEqual(status("managed_cdp"), dict(state="logged_out", message="本机尚未登录，请点击“登录 WPS”。"))
        with self.assertRaisesRegex(ValueError, "业务适配进程"):
            status("cdp")
        (self.data / "modules/upload/wps_writer/wps-auth-state.json").write_text('{"schema":"wps_auth_state","cookies":[]}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "业务适配进程"):
            status("managed_cdp")
        self.assertEqual(list(self.data.rglob("*.lock")), [])

    def test_native_log_export_redacts_and_never_replaces_existing_files(self):
        self.native_only()
        params = dict(tool_id="report", text="输出\npassword=fixture\nhttps://example.invalid/?private=fixture")
        paths = [Path(self.call("ui.logs.save", params)) for _ in range(2)]
        self.assertNotEqual(*paths)
        for path in paths:
            self.assertTrue(path.parent.samefile(self.data / "core/logs/report"))
            self.assertEqual(path.read_text("utf-8"), "输出\npassword=[已隐藏]\nhttps://example.invalid/?[参数已隐藏]")
        with self.assertRaisesRegex(ValueError, "未知工具"):
            self.call("ui.logs.save", dict(params, tool_id="../other"))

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
        self.assertEqual(len(self.call("catalog")), 17)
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
            "from shared.common.task_output import record_task_output\n"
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
        target = self.workspace / 'modules/upload/wps_writer/wps_operations.py'
        target.parent.mkdir(parents=True, exist_ok=True)
        source = (ROOT / 'modules/upload/wps_writer/wps_operations.py').read_text(encoding='utf-8')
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
        self.assertEqual(len(self.call("catalog")), 17)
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
                "from shared.auth.qingneng_login import LoginError\n"
                "from shared.auth.cli_login import emit_login_error\n"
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
from shared.common.cancellation import checkpoint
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
        target = self.workspace / "modules/collectors/market_table/update_market_table.py"
        target.parent.mkdir(parents=True, exist_ok=True)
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

    @unittest.skipUnless(os.name == "nt", "Windows on-demand WPS login and HTTP status")
    def test_wps_login_auto_saves_cookies_closes_window_and_checks_status_over_http(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        from shared.common.platform import find_windows_browser
        browser = find_windows_browser()
        if browser is None:
            self.skipTest("Microsoft Edge or Google Chrome is required")

        state = {"logged_in": True}

        class LoginFixture(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == '/status':
                    has_cookie = 'wps_sid=fixture-sid' in (self.headers.get('Cookie') or '')
                    if state['logged_in'] and has_cookie:
                        self.send_response(200)
                        content = b'{"result":"ok","userid":7}'
                    else:
                        self.send_response(403)
                        content = b'{"result":"userNotLogin"}'
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    self.wfile.write(content)
                else:
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/html')
                    self.send_header('Set-Cookie', 'wps_sid=fixture-sid; Path=/')
                    self.end_headers()
                    self.wfile.write(b'<html><title>WPS login fixture</title>Logged in</html>')

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(('127.0.0.1', 0), LoginFixture)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f'http://127.0.0.1:{server.server_port}'
        target = self.workspace / 'modules/upload/wps_writer/wps_operations.py'
        target.parent.mkdir(parents=True, exist_ok=True)
        legacy_profile = target.parent / 'wps-browser-profile'
        legacy_profile.mkdir()
        (legacy_profile / 'legacy.dat').write_text('old', encoding='utf-8')
        source = (ROOT / 'modules/upload/wps_writer/wps_operations.py').read_text(encoding='utf-8')
        source += (
            f'\nWPS_LOGIN_STATUS_URL = {base + "/status"!r}\n'
            f'WPS_AUTH_COOKIE_DOMAINS = ("kdocs.cn", "wps.cn", "127.0.0.1", "localhost")\n'
        )
        target.write_text(source, encoding='utf-8')
        config = json.dumps(dict(browser_mode='managed_cdp', cdp_url='http://127.0.0.1:9222'))
        values = dict(config=config, operation=json.dumps(dict(initial_url=base + '/login', timeout_seconds=15)))
        try:
            task = self.finish(self.start(tool_id='wps-writer', action='login', values=values), timeout=60)
            self.assertEqual(task['state'], 'succeeded', task)
            self.assertEqual(task['result']['state'], 'logged_in', task)
            self.assertTrue((target.parent / 'wps-auth-state.json').is_file())
            self.assertFalse((target.parent / 'wps-chrome.pid').exists())
            self.assertFalse(legacy_profile.exists())

            task = self.finish(self.start(tool_id='wps-writer', action='status',
                values=dict(config=config), request_id='wps-status-in'), timeout=30)
            self.assertEqual(task['state'], 'succeeded', task)
            self.assertEqual(task['result']['state'], 'logged_in', task)

            state['logged_in'] = False
            task = self.finish(self.start(tool_id='wps-writer', action='status',
                values=dict(config=config), request_id='wps-status-out'), timeout=30)
            self.assertEqual(task['state'], 'succeeded', task)
            self.assertEqual(task['result']['state'], 'logged_out', task)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    @unittest.skipUnless(os.name == 'nt', 'Windows browser discovery without PATH')
    def test_wps_login_browser_survives_with_empty_path(self):
        self.test_wps_login_auto_saves_cookies_closes_window_and_checks_status_over_http()

    def test_host_disconnect_waits_for_cooperative_write(self):
        marker = self.workspace / "completed.txt"
        target = self.workspace / "modules/collectors/market_table/update_market_table.py"
        target.parent.mkdir(parents=True, exist_ok=True)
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

    def test_market_preview_fetch_rpc_and_reuse_preview_credentials_contract(self):
        # reuse_preview=True skips credential gate for run, but login still requires it.
        self.assertTrue(self.call("ui.requires_credentials", {"tool_id": "market-report", "action": "run", "values": {}}))
        self.assertFalse(self.call("ui.requires_credentials", {"tool_id": "market-report", "action": "run", "values": {"reuse_preview": True}}))
        self.assertTrue(self.call("ui.requires_credentials", {"tool_id": "market-report", "action": "login", "values": {"reuse_preview": True}}))

        # Start preview fetch in isolated workspace with no Qingneng credentials: finishes cleanly with warning.
        started = self.call("ui.market.fetch.start", {"date": "2026-10-15"})
        self.assertIn("generation", started)
        self.assertIn("running", started)
        deadline = time.monotonic() + 10
        status = started
        while status.get("running") and time.monotonic() < deadline:
            time.sleep(0.05)
            status = self.call("ui.market.fetch.status", {})
        self.assertFalse(status["running"], status)
        self.assertTrue(status["done"], status)
        self.assertEqual(status["error"], "")
        self.assertEqual(status["data"]["report_date"], "2026-10-15")
        self.assertTrue(any("未配置清能网站账号" in w for w in status["warnings"]), status["warnings"])

        cancelled = self.call("ui.market.fetch.cancel", {})
        self.assertTrue(cancelled["cancelled"])
        self.assertFalse(cancelled["running"])
