"""Exercise real JSON transport and owned business processes, without live accounts."""
from __future__ import annotations
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "core")]
from toolbox.service import ToolboxService
from toolbox.runtime import ToolPaths
from shared.common.platform import process_is_alive
from toolbox.workflows import validate, plan

TOOLBOX_TEST_TAGS = ()


class HeadlessProtocolTests(unittest.TestCase):
    def test_python_bridge_answers_first_sheet_request_before_next_input(self):
        from openpyxl import Workbook
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "工作表.xlsx"
            book = Workbook()
            book.active.title = "第一页"
            book.save(path)
            book.close()
            self.assert_first_read_replies(path, "ui.local.sheets", ["第一页"])

    def test_python_bridge_answers_first_pdf_date_request_before_next_input(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp)
            parser = Path("modules/reports/daily_pdf_parser/gd_pdf_tool/parser.py")
            (workspace / parser).parent.mkdir(parents=True)
            shutil.copy2(ROOT / parser, workspace / parser)
            text = b"BT /F 12 Tf 50 150 Td (2026-03-11) Tj ET"
            objects = (
                b"<< /Type /Catalog /Pages 2 0 R >>",
                b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
                b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] "
                b"/Resources << /Font << /F 4 0 R >> >> /Contents 5 0 R >>",
                b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
                b"<< /Length %d >>\nstream\n" % len(text) + text + b"\nendstream",
            )
            pdf = bytearray(b"%PDF-1.4\n")
            offsets = []
            for index, body in enumerate(objects, 1):
                offsets.append(b"%010d 00000 n \n" % len(pdf))
                pdf += b"%d 0 obj\n" % index + body + b"\nendobj\n"
            start = len(pdf)
            pdf += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(offsets)
            pdf += b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % start
            path = workspace / "input.pdf"
            path.write_bytes(pdf)
            self.assert_first_read_replies(path, "ui.daily.date", "2026-03-11")

    def assert_first_read_replies(self, path, method, result):
        from shared.common.platform import hidden_process_options
        temp = str(path.parent)
        env = dict(os.environ, TOOLBOX_CODE_ROOT=temp, TOOLBOX_DATA_ROOT=temp,
                   PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        with subprocess.Popen([sys.executable, "-B", ROOT / "desktop/python/service_bridge.py",
                               "--workspace", temp], cwd=temp, env=env, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              text=True, encoding="utf-8", **hidden_process_options()) as proc:
            # Sending EOF together with the request masks the Windows import hang.
            rows = []

            def read_reply():
                for line in proc.stdout:
                    row = json.loads(line)
                    if row.get("id") == 1:
                        rows.append(row)
                        break

            reader = threading.Thread(target=read_reply, daemon=True)
            reader.start()
            proc.stdin.write(json.dumps(dict(id=1, method=method, params=dict(path=str(path)))) + "\n")
            proc.stdin.flush()
            reader.join(15)
            timed_out = reader.is_alive()
            proc.stdin.close()
            try:
                proc.wait(timeout=10)
            finally:
                if proc.poll() is None:
                    proc.kill()
            reader.join(2)
            self.assertFalse(timed_out, f"{method} 首次请求等待了下一条输入")
            self.assertEqual(rows, [dict(id=1, result=result)])
            self.assertEqual(proc.returncode, 0)

    def test_real_transport_has_no_tk_and_recovers_from_invalid_json(self):
        script = '''import sys, json
from pathlib import Path
sys.path[:0] = [str(Path.cwd()), str(Path.cwd() / "core"), str(Path.cwd() / "desktop/python")]
from service_bridge import serve
from datetime import date
from toolbox.market_manual_data import normalize_manual_json
normalize_manual_json("{}", date(2026, 10, 20))
assert "tkinter" not in sys.modules
serve(Path.cwd())
assert "tkinter" not in sys.modules
'''
        proc = subprocess.run([sys.executable, "-B", "-c", script], cwd=ROOT,
            input='bad\n{"id":1,"method":"ping"}\n{"id":2,"method":"catalog"}\n{"id":3,"method":"shutdown"}\n',
            text=True, capture_output=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = [json.loads(v) for v in proc.stdout.splitlines()]
        replies = {row['id']: row for row in rows if 'id' in row}
        self.assertIn('error', replies[None])
        self.assertEqual(replies[None]['error_detail']['stage'], 'rpc')
        self.assertEqual(replies[None]['error_detail']['code'], 'input')
        self.assertEqual(replies[1]['result']['protocol'], 3)
        self.assertEqual(len(replies[2]['result']), 17)
        self.assertEqual(rows[-1]['event']['kind'], 'service-closed')


class ServiceTaskTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        script = self.root / 'modules/collectors/online_energy/export_online_energy.py'
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text('import sys\nprint("sample-output",flush=True)\n')
        self.service = ToolboxService(self.root)
        self.params = dict(tool_id='online-energy', action='run', request_id='one', values=dict(start_date='2026-10-20', end_date='2026-10-20'))
    def tearDown(self):
        self.service.registry.shutdown(timeout=5)
        self.temp.cleanup()
    def finish(self, task_id):
        deadline = time.monotonic() + 10
        while self.service.registry.has_running_tasks() and time.monotonic() < deadline:
            self.service.collect_events(); time.sleep(.02)
        self.service.collect_events()
        return self.service.registry.snapshot(task_id)
    def test_maintenance_retains_pending_active_and_unmanaged_files(self):
        root = self.root
        runs = root / "logs/runs"
        runs.mkdir(parents=True)
        db_path = root / ".toolbox/task_history.sqlite3"
        now = datetime.now()
        fixture = [
            ("success-log", "succeeded", 0, 8, 8),
            ("failure-log", "failed", 0, 8, 8),
            ("old", "cancelled", 0, 41, 41),
            ("pending", "failed", 1, 10, 50),
            ("running", "running", 0, None, 50),
            ("linked", "failed", 0, 50, 50),
            ("fresh-log", "succeeded", 0, 10, 2),
            ("shared-old", "succeeded", 0, 50, 50),
            ("shared-live", "running", 0, None, 50),
        ]
        logs = {}
        sentinel = root / "synthetic-business.xlsx"
        sentinel.write_text("synthetic-input-value")
        with closing(sqlite3.connect(db_path)) as db, db:
            for index, (task_id, state, pending, age, mtime_age) in enumerate(fixture):
                path = runs / f"20260101_120000_{index:08x}.log"
                if task_id == "linked":
                    os.link(sentinel, path)
                elif task_id == "shared-live":
                    path = logs["shared-old"]
                else:
                    path.write_text("synthetic-log-value")
                logs[task_id] = path
                changed = (now - timedelta(days=mtime_age)).timestamp()
                os.utime(path, (changed, changed))
                finished = (now - timedelta(days=age)).isoformat() if age is not None else None
                meta = dict(name="synthetic-name-value", outputs=[str(sentinel)], log_path=str(path),
                            error_detail=dict(code="network", message="synthetic-message-value"))
                db.execute("INSERT INTO tasks VALUES (?,?,?,?,?,?,NULL,NULL)",
                           (task_id, state, os.getpid() if age is None else None, finished,
                            pending, json.dumps(meta)))
        unmanaged = runs / "20200101_120000_0badcafe.log"
        unmanaged.write_text("external log")
        call = lambda **params: self.service.call("tasks.maintenance", params)
        original = call()["policy"]
        updated = {**original, "history_days": 40, "upload_days": 360}
        with self.assertRaisesRegex(ValueError, "覆盖"):
            call(action="save", policy={**updated, "history_days": 1})
        self.assertEqual(call(action="save", policy=updated)["policy"], updated)
        self.assertTrue(call(action="auto")["deferred"])
        self.assertTrue(logs["old"].exists())
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("UPDATE tasks SET owner_pid=NULL WHERE state='running'")
        first = call(action="auto")
        self.assertEqual(first["last_cleanup"]["history"], 1)
        self.assertEqual(first["last_cleanup"]["logs"], 2)
        self.assertEqual(first["last_cleanup"]["skipped"], 3)
        self.assertFalse(call(action="auto")["cleaned"])
        self.assertEqual({key for key, path in logs.items() if not path.exists()}, {"success-log", "old"})
        self.assertTrue(unmanaged.exists())
        self.assertEqual(sentinel.read_text(), "synthetic-input-value")
        exported = call(action="export")
        content = Path(exported["path"]).read_text(encoding="utf-8")
        self.assertNotIn("synthetic-", content)
        self.assertNotIn("log_path", content)
        report = json.loads(content)
        self.assertEqual(report["counts"], dict(active=2, pending=1, succeeded=2, failed=1, cancelled=0))
        self.assertEqual(report["failure_categories"], {"network": 1})
        self.assertEqual(report["policy"], updated)
        self.assertEqual(call(action="clean")["last_cleanup"]["logs"], 0)
        (db_path.parent / "task-retention.json").write_text('{"upload_days":1}')
        self.assertTrue(call(action="status")["invalid_policy"])
        self.assertFalse(call(action="clean")["cleaned"])
        self.assertFalse(call(action="save", policy=updated)["invalid_policy"])
    def test_real_worker_streams_logs_and_deduplicates_request(self):
        task_id = self.service.call('start', self.params)
        self.assertEqual(self.service.call('start', self.params), task_id)
        snapshot = self.finish(task_id)
        self.assertEqual(snapshot.state.value, 'succeeded', snapshot.error)
        self.assertTrue(snapshot.result)
        batch = self.service.call('events', dict(after=0))
        self.assertTrue(any('sample-output' in e['message'] for e in batch['events']))
        self.assertFalse(self.service.call('events', dict(after=batch['cursor']))['events'])
        self.assertEqual(self.service.call('start', self.params), task_id)
        self.service.registry.shutdown()
        self.service = ToolboxService(self.root)
        self.assertEqual(self.service.call('start', self.params), task_id)
        self.assertEqual(len(self.service.snapshots()), 1)
        self.assertEqual(self.service.registry.snapshot(task_id).started_at, snapshot.started_at)
        with self.assertRaisesRegex(ValueError, '不同参数'):
            self.service.call('start', {**self.params, 'values': {'start_date': '2026-10-21', 'end_date': '2026-10-21'}})
    def test_business_failure_retains_first_exception_and_exit_code(self):
        self.service.paths.online_energy.write_text('raise RuntimeError("first-business-failure")\n')
        task_id = self.service.call('start', self.params)
        snapshot = self.finish(task_id)
        self.assertEqual(snapshot.state.value, 'failed')
        self.assertIn('退出码 1', str(snapshot.error))
        self.assertIn('first-business-failure', str(snapshot.error))
        text = ''.join(e['message'] for e in self.service.call('events', {})['events'])
        self.assertIn('first-business-failure', text)
    def test_noninterruptible_write_blocks_close(self):
        release = threading.Event()
        self.service.registry.start_callable('write', lambda token, emit: release.wait(5), cancellable=False)
        try:
            with self.assertRaisesRegex(ValueError, '不可安全中断'):
                self.service.call('shutdown', {'cancel': True})
            self.assertFalse(self.service.closed.is_set())
        finally:
            release.set()
    def test_cancel_terminates_worker_and_owned_child(self):
        self.service.paths.online_energy.write_text(
            'import os,time\n'
            'print(f"started:{os.getpid()}:{os.getppid()}",flush=True)\n'
            'time.sleep(60)\n')
        task_id = self.service.call('start', self.params)
        deadline = time.monotonic() + 10
        owned_pids = None
        while time.monotonic() < deadline:
            events = self.service.call('events', {})['events']
            ready = next((e['message'].strip() for e in events
                          if e['message'].startswith('started:')), None)
            if ready:
                owned_pids = tuple(int(pid) for pid in ready.split(':')[1:])
                break
            snapshot = self.service.registry.snapshot(task_id)
            self.assertIn(snapshot.state.value, {'created', 'running'},
                          f'{snapshot!r}; events={events!r}')
            time.sleep(.01)
        self.assertIsNotNone(owned_pids, f'worker not ready; events={events!r}')
        self.assertTrue(self.service.call('cancel', {'task_id': task_id}))
        snapshot = self.finish(task_id)
        self.assertEqual(snapshot.state.value, 'cancelled',
                         f'{snapshot!r}; events={self.service.call("events", {})!r}')
        self.assertFalse(self.service.registry.has_running_tasks())
        for pid in owned_pids:
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                if not process_is_alive(pid):
                    break
                time.sleep(.01)
            else:
                self.fail(f'owned process {pid} survived cancellation')
    def test_cancel_before_worker_launch_does_not_run_business_script(self):
        from toolbox.tasks import ProcessRunner

        marker = self.root / 'unexpected-business-start'
        self.service.paths.online_energy.write_text(
            f'from pathlib import Path\nPath({str(marker)!r}).touch()\n')
        entered, release = threading.Event(), threading.Event()
        original_run = ProcessRunner.run
        def delayed_run(runner, *args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise TimeoutError('test did not release worker launch')
            return original_run(runner, *args, **kwargs)

        with patch.object(ProcessRunner, 'run', delayed_run):
            task_id = self.service.call('start', self.params)
            try:
                self.assertTrue(entered.wait(2))
                self.assertTrue(self.service.call('cancel', {'task_id': task_id}))
            finally:
                release.set()
            snapshot = self.finish(task_id)
        self.assertEqual(snapshot.state.value, 'cancelled', repr(snapshot))
        self.assertFalse(marker.exists())
    def test_unknown_action_and_shell_input_are_rejected(self):
        with self.assertRaises(ValueError):
            self.service.call('start', {**self.params, 'action': 'shell'})
        with self.assertRaises(ValueError):
            self.service.call('start', {**self.params, 'values': {'start_date':'2026-10-20', 'end_date':'2026-10-20', 'command':'echo wrong'}})
    def test_credentials_api_never_returns_password(self):
        with patch('toolbox.service.CredentialStore') as store:
            store.return_value.load.return_value = dict(username='sample', password='private')
            result = self.service.call('credentials.get', {})
            self.assertEqual(result, dict(username='sample', configured=True))
            self.assertNotIn('private', json.dumps(result))
    def test_verify_checks_saved_credentials_without_returning_them(self):
        self.service.call("credentials.save", {"username": "sample-account", "password": "example-test"})
        with patch("shared.auth.qingneng_login.verify_credentials") as verify:
            self.assertEqual(self.service.call("credentials.verify", {}), {"valid": True})
            verify.assert_called_once_with("sample-account", "example-test")

    def test_catalog_defaults_are_resolved_at_call_time(self):
        with patch("toolbox.service.desktop_catalog", side_effect=[[{"id": "older"}], [{"id": "newer"}]]) as catalog:
            self.assertEqual(self.service.call("catalog", {}), [{"id": "older"}])
            self.assertEqual(self.service.call("catalog", {}), [{"id": "newer"}])
            self.assertEqual(catalog.call_count, 2)

    def test_failed_task_can_retry_after_service_restart(self):
        script = self.root / 'modules/collectors/online_energy/export_online_energy.py'
        script.write_text('raise RuntimeError("isolated first failure")\n')
        first = self.service.start(self.params)
        self.assertEqual(self.finish(first).state.value, "failed")
        self.assertIn("isolated first failure", Path(self.service.registry.snapshot(first).log_path).read_text(encoding="utf-8"))
        detail = self.service.snapshots()[0]["error_detail"]
        self.assertEqual(detail["exit_code"], 1)
        self.service.registry.shutdown()
        self.service = ToolboxService(self.root)
        self.assertEqual(self.service.snapshots()[0]["error_detail"], detail)
        script.write_text('print("retry complete")\n')
        second = self.service.call("retry", {"task_id": first})
        self.assertNotEqual(first, second)
        self.assertEqual(self.finish(second).state.value, "succeeded")

    def test_nonfinite_threshold_rejected_before_task_creation(self):
        source = self.root / 'source.xlsx'; source.touch()
        topology = self.root / 'topology.md'; topology.touch()
        with self.assertRaises(ValueError):
            self.service.call('prepare_task', dict(tool_id='section-analysis', values=dict(files=[str(source)], topology_path=str(topology), output_root=str(self.root/'output'), threshold='nan')))
        self.assertFalse(self.service.registry.snapshots())
    def test_event_history_is_bounded_and_reports_a_gap(self):
        from toolbox.tasks import TaskEvent, TaskEventKind
        for index in range(3000):
            self.service.registry.events.publish(TaskEvent('sample', TaskEventKind.LOG, message=str(index)))
        self.assertEqual(self.service.registry.events.pending_count, 2000)
        batch = self.service.call('events', dict(after=0))
        self.assertTrue(batch['truncated'])
        self.assertEqual(len(batch['events']), 500)
    def test_ui_retry_after_an_uncertain_response_reuses_the_accepted_task(self):
        from toolbox.ui_tasks import RemoteTaskRegistry
        from toolbox.tasks import CancellationToken
        service = self.service
        class UncertainTransport:
            first = True
            def call(self, method, params=None):
                result = service.call(method, params or {})
                if method == 'start' and self.first:
                    self.first = False
                    raise TimeoutError('response lost after acceptance')
                return result
        registry = RemoteTaskRegistry(UncertainTransport())
        values = dict(start_date='2026-10-20', end_date='2026-10-20')
        with self.assertRaises(TimeoutError):
            registry.execute_remote('online-energy', 'run', values, CancellationToken(), lambda _: None)
        task_id = service.registry.snapshots()[0].task_id
        self.finish(task_id)
        result = registry.execute_remote('online-energy', 'run', values, CancellationToken(), lambda _: None)
        self.assertTrue(result)
        self.assertEqual(len(service.registry.snapshots()), 1)
    def test_login_does_not_require_business_outputs_or_overwrite_confirmation(self):
        from toolbox.workflows import execute
        for tool_id in ('daily-pdf-parser', 'summary-upload'):
            with self.subTest(tool_id=tool_id):
                values = validate(ToolPaths(ROOT), tool_id, 'login', {})
                self.assertEqual(ToolboxService.confirmation(tool_id, 'login', values), '')
                with patch('toolbox.workflows.subprocess.run') as run:
                    result = execute(ToolPaths(ROOT), tool_id, 'login', values)
                run.assert_called_once()
                self.assertEqual(result['outputs'], [])

    def test_private_upload_is_protected_from_service_cancellation(self):
        from desktop.python.service_compat import dispatch
        file = self.root / 'sample.xlsx'
        file.write_bytes(b'isolated test input')
        params = dict(tool_id='private-batch-upload', action='run', values=dict(files=[str(file)]))
        prepared = dispatch(ROOT, '__prepare_start', params)
        self.assertFalse(prepared['cancellable'])
        self.assertTrue(prepared['cooperative'])
        self.assertFalse(ToolboxService.cancellable('private-batch-upload', 'run', prepared['values']))
        self.assertTrue(ToolboxService.cancellable('private-batch-upload', 'login', {}))

    def test_batch_review_is_required_and_preserved_through_the_worker(self):
        uploader = ToolPaths(self.root).private_uploader
        uploader.parent.mkdir(parents=True, exist_ok=True)
        # No browser or business endpoint. Check the actual worker argv with an isolated fixture.
        uploader.write_text("""
const args = process.argv.slice(2);
const token = 'b'.repeat(64);
if (args.includes('--no-verify') || !args.includes('--file')) process.exit(20);
if (args.includes('--review-only')) {
  console.log(JSON.stringify({token, count: 1, previous: [1], changed: [1], invalid: [2]}));
} else if (args[args.indexOf('--batch-review') + 1] !== token) process.exit(21);
""", encoding="utf-8")
        file = self.root / 'sample,one.csv'
        file.write_bytes(b'fixture')
        params = dict(tool_id='private-batch-upload', action='run', field_feedback=True,
                      values=dict(files=[str(file), str(self.root / 'invalid.csv')], verify=False))
        with self.assertRaisesRegex(ValueError, '先核对'):
            self.service.start(dict(params, request_id='missing-review', confirmed=True))
        review = self.service.call('prepare_task', params)
        self.assertIn('内容已变更', review['confirmation'])
        self.assertIn('文件序号 2', review['confirmation'])
        self.assertNotIn('verify', review['values'])
        request = dict(params, values=review['values'], request_id='batch-review')
        with self.assertRaisesRegex(ValueError, '请先确认'):
            self.service.start(request)
        snapshot = self.finish(self.service.start(dict(request, confirmed=True)))
        self.assertEqual(snapshot.state.value, 'succeeded', snapshot.message)
        self.assertFalse(snapshot.pending_verification)

    def test_batch_uncertain_submission_is_protected_and_command_is_not_logged(self):
        uploader = ToolPaths(self.root).private_uploader
        uploader.parent.mkdir(parents=True, exist_ok=True)
        uploader.write_text("process.exit(5);", encoding='utf-8')
        request = dict(tool_id='private-batch-upload', action='run', request_id='unclear',
                       confirmed=True, values=dict(files=['sensitive-filename.csv'], batch_review='a' * 64))
        snapshot = self.finish(self.service.start(request))
        self.assertEqual(snapshot.state.value, 'failed')
        self.assertTrue(snapshot.pending_verification)
        self.assertEqual(snapshot.error_detail['code'], 'verification_pending')
        self.assertIsNone(snapshot.replay)
        self.assertNotIn('sensitive-filename', Path(snapshot.log_path).read_text(encoding='utf-8'))

    def test_wps_inspection_forwards_the_original_range_requests(self):
        from toolbox.workflows import execute_wps
        requests = [['https://example.invalid/doc', 'Sheet1', 'A1:B1', 1, 2]]
        operation = dict(method='read_online_ranges', arguments=dict(
            requests=requests, browser_mode='cdp', cdp_url='http://127.0.0.1:9222'))
        with patch('modules.upload.wps_writer.wps_operations.read_online_ranges', return_value=[[[1, 2]]]) as read:
            result = execute_wps('inspect', dict(operation=json.dumps(operation)), lambda _: None)
        self.assertEqual(result, [[[1, 2]]])
        self.assertEqual(read.call_args.kwargs['requests'], requests)

    def test_wps_partial_batch_checkpoints_and_requires_target_review(self):
        from toolbox.workflows import execute_wps
        from toolbox.wps_recovery import read_pending
        from modules.upload.wps_writer import wps_operations

        paths = self.service.paths
        urls = [f'https://example.invalid/document/{index}' for index in range(3)]
        config = {'configs': [
            dict(name=f'测试 {index}', kdocs_url=url,
                 regions=[dict(target_sheet='目标', target_start='A1', target_end='A1')])
            for index, url in enumerate(urls)
        ]}
        values = dict(config=json.dumps(config), selected_indexes='1,2,3')
        def prepare(mappings, **_):
            return [wps_operations.PreparedMapping(
                index, mapping.kdocs_url, 'source.xlsx', '来源', 'A1', '目标', 'A1', 'A1', 1, 1, [[1]],
            ) for index, mapping in enumerate(mappings, 1)]

        written = []
        def write(url, group, *_args, **_kwargs):
            pending = read_pending(paths)
            self.assertEqual(pending['targets'][urls.index(url)]['state'], 'unknown')
            self.assertNotIn(url, json.dumps(pending))
            written.append(url)
            if url == urls[1] and written.count(url) == 1:
                raise RuntimeError('模拟保存中断')
            return dict(saved=True, results=[dict(index=group[0].index, value=[[1]])])

        def run(**override):
            return execute_wps('run', dict(values, **override), lambda _: None, paths=paths)

        with (patch.object(wps_operations, 'prepare_mappings', side_effect=prepare),
              patch.object(wps_operations, 'write_to_wps', side_effect=write)):
            with self.assertRaisesRegex(RuntimeError, '模拟保存中断'):
                run()
            pending = self.service.call('wps.recovery', {'config': config})
            self.assertEqual([target['state'] for target in pending['targets']],
                             ['verified', 'unknown', 'pending'])
            self.assertEqual([target['indexes'] for target in pending['targets']], [[0], [1], [2]])
            recovery = dict(revision=pending['revision'])
            with self.assertRaisesRegex(ValueError, '尚未核对'):
                run()
            with self.assertRaisesRegex(ValueError, '已完成'):
                run(selected_indexes='1', operation=json.dumps(recovery))
            with self.assertRaisesRegex(ValueError, '结果不明'):
                run(selected_indexes='2', operation=json.dumps(recovery))
            run(selected_indexes='2', operation=json.dumps(dict(recovery, reviewed=True)))
            with self.assertRaisesRegex(ValueError, '尚未核对'):
                run(selected_indexes='3', operation=json.dumps(recovery))
            run(selected_indexes='3', operation=json.dumps({'revision': read_pending(paths)['revision']}))
        self.assertEqual(written, [urls[0], urls[1], urls[1], urls[2]])
        self.assertIsNone(read_pending(paths))

    def test_summary_upload_keeps_preview_through_prepare_and_rejects_changed_files(self):
        from openpyxl import Workbook
        from toolbox.workflows import execute

        source = self.root / 'review'
        source.mkdir()
        file = source / '日前交易结果查询(2026-10-20).xlsx'
        book = Workbook()
        book.active.title = '海门#1机组'
        book.save(file)
        book.close()
        tool = 'summary-upload'
        values = dict(input_dir=str(source), mode='upload')
        preview_values = validate(self.service.paths, tool, 'preview', values)
        preview = execute(self.service.paths, tool, 'preview', preview_values)
        [group] = preview['upload_preview']['groups']
        self.assertEqual(group['unit'], '海门')
        self.assertIn(str(Path('海门') / file.name), group['files'][0])
        payload = dict(tool_id=tool, values=values, field_feedback=True)
        with patch('toolbox.workflows.node_executable', return_value='node'):
            response = self.service.call('prepare_task', payload)
            self.assertIn('请先预览', response['field_error']['message'])
            for key in ('review_fingerprint', 'output_review', 'output_file'):
                values[key] = preview[key]
            prepared = self.service.call('prepare_task', payload)['values']
            self.assertEqual(prepared['review_fingerprint'], preview['review_fingerprint'])
            copy = file.with_name('日前交易结果查询(2026-10-21).xlsx')
            copy.write_bytes(file.read_bytes())
            with self.assertRaisesRegex(ValueError, '重新预览'):
                execute(self.service.paths, tool, 'run', prepared)
        self.assertTrue(file.exists())
        self.assertFalse((source / '海门').exists())

    def test_real_summary_workbook_values_and_formats_are_read_back(self):
        from openpyxl import Workbook, load_workbook
        source = self.root / 'review'
        station = source / '海门'
        station.mkdir(parents=True)
        for label, day, price in [('日前', '2026-10-20', '711.47'), ('实时', '2026-10-18', '625.33')]:
            book = Workbook()
            sheet = book.active
            sheet.title = '海门#1机组'
            sheet.append(['时刻', '电量(MWh)', '标签', '出清电价', '结算电价'])
            for hour in range(24):
                sheet.append([f'{hour:02d}:00', f'{hour + 1}.125', '', '1.00', price])
            book.save(station / f'1号机{label}交易结果查询({day}).xlsx')
            book.close()
        self.service = ToolboxService(ROOT)
        output = source / f'{source.name}_汇总.xlsx'
        values = dict(input_dir=str(source), mode='summary')
        original_files = {file: file.read_bytes() for file in station.glob('*.xlsx')}
        preview_id = self.service.call('start', dict(tool_id='summary-upload', action='preview',
            request_id='summary-preview', values=values))
        preview = self.finish(preview_id)
        self.assertEqual(preview.state.value, 'succeeded', preview.error)
        self.assertCountEqual(preview.result['files'], [['海门', path.name] for path in original_files])
        self.assertTrue(preview.result['review_fingerprint'])
        self.assertEqual(preview.result['output_review'], 'new')
        self.assertFalse(output.exists())
        for path, original in original_files.items():
            self.assertEqual(path.read_bytes(), original)

        values.update(review_fingerprint=preview.result['review_fingerprint'],
                      output_review=preview.result['output_review'])
        task_id = self.service.call('start', dict(tool_id='summary-upload', action='run',
            request_id='summary-sample', confirmed=True, values=values))
        snapshot = self.finish(task_id)
        self.assertEqual(snapshot.state.value, 'succeeded', snapshot.error)
        book = load_workbook(output, data_only=True)
        try:
            sheet = book['海门']
            self.assertEqual(sheet['B4'].value, 1.125)
            self.assertEqual(sheet['C4'].value, 711.47)
            realtime_energy = next(cell.column for cell in sheet[3] if cell.value == '实时电量\n（MWh）')
            realtime_price = next(cell.column for cell in sheet[3] if cell.value == '实时电价\n（元/MWh）')
            self.assertEqual(sheet.cell(4, realtime_energy).value, 1.125)
            self.assertEqual(sheet.cell(4, realtime_price).value, 625.33)
            self.assertEqual(sheet['B4'].number_format, '0.000')
            self.assertEqual(sheet['C4'].number_format, '0.00')
        finally:
            book.close()


class CommandContracts(unittest.TestCase):
    def test_market_report_uses_the_detected_workbook_date_when_omitted(self):
        from datetime import date
        from openpyxl import Workbook

        with tempfile.TemporaryDirectory() as folder:
            paths = ToolPaths(Path(folder))
            file = paths.workspace / 'sample.xlsx'
            book = Workbook()
            book.active.title = '新快报'
            book.active['A6'] = date(2026, 8, 21)
            book.save(file)
            book.close()
            values = validate(paths, 'market-report', 'run', dict(
                day_report=str(file), previous_report=str(file), d2_report=str(file)))
            with patch('toolbox.market_report_dates.report_date_from_day_report') as identify:
                command, _ = plan(paths, 'market-report', 'run', values)[0]
            identify.assert_not_called()
            self.assertEqual(values['report_date'], '2026-08-21')
            self.assertEqual(command[2], '2026-08-21')
            self.assertNotIn('--reuse-preview', command)

            reused = validate(paths, 'market-report', 'run', dict(
                day_report=str(file), previous_report=str(file), d2_report=str(file),
                reuse_preview=True))
            reused_cmd, _ = plan(paths, 'market-report', 'run', reused)[0]
            self.assertIn('--reuse-preview', reused_cmd)

    def test_mismatched_station_workbooks_are_rejected_before_execution(self):
        with tempfile.TemporaryDirectory() as folder:
            paths = ToolPaths(Path(folder))
            book = paths.workspace / '2026年分析表-鮀莲.xlsx'
            book.touch()
            for tool, action in [('power-benefit', 'preview'), ('spot-price', 'run')]:
                with self.subTest(tool=tool), self.assertRaisesRegex(ValueError, '归湖.*鮀莲'):
                    validate(paths, tool, action, dict(guihu_selected=True, guihu_workbook=str(book)))

    def test_transaction_optional_date_and_backup_flags_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            workbook = Path(directory)/'book.xlsx'; workbook.touch()
            paths = ToolPaths(ROOT)
            values = validate(paths, 'transaction-info', 'run', dict(workbook=str(workbook), start_date='', end_date='2026-10-20', create_backup=False))
            command, _ = plan(paths, 'transaction-info', 'run', values)[0]
            self.assertIn('--no-backup', command)
            self.assertNotIn('--start-date', command)
            self.assertEqual(command[command.index('--end-date')+1], '2026-10-20')
    def test_only_selected_spot_workbooks_are_required(self):
        with tempfile.TemporaryDirectory() as directory:
            workbook = Path(directory)/'book.xlsx'; workbook.touch()
            paths = ToolPaths(ROOT)
            values = validate(paths, 'spot-price', 'run', dict(guihu_workbook=str(workbook), guihu_selected=True, tuolian_selected=False, haifeng_selected=False, overwrite=False, create_backup=True))
            command, _ = plan(paths, 'spot-price', 'run', values)[0]
            self.assertEqual(command[-1], '--skip-existing')
            self.assertNotIn('--tuolian-workbook', command)
            self.assertNotIn('--no-backup', command)

if __name__ == '__main__': unittest.main()
