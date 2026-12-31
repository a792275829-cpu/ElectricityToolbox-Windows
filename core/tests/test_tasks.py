from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path

TOOLBOX_TEST_TAGS = ()


class TaskModelTests(unittest.TestCase):
    def test_snapshot_is_immutable_and_token_cancels(self) -> None:
        from toolbox.tasks import CancellationToken, TaskCancelled, TaskSnapshot, TaskState

        snapshot = TaskSnapshot(task_id="task-1", name="示例")
        self.assertEqual(TaskState.CREATED, snapshot.state)
        with self.assertRaises(Exception):
            snapshot.state = TaskState.RUNNING  # type: ignore[misc]

        token = CancellationToken()
        token.cancel()
        with self.assertRaises(TaskCancelled):
            token.raise_if_cancelled()


class TaskQueueTests(unittest.TestCase):
    def test_aging_fifo_and_independent_light_tasks(self):
        from toolbox.tasks.scheduler import AGE_SECONDS, Queue, Resources, Ticket

        queue = Queue()
        for key in ("a", "b", "older", "urgent", "light"):
            ticket = Ticket(Resources(heavy=key != "light"), 2 if key == "urgent" else 0, False)
            if key == "older":
                ticket.added -= 2 * AGE_SECONDS
            queue.jobs[key] = ticket
            queue.dispatch()
        self.assertTrue(queue.waiting("urgent"))
        self.assertEqual(queue.jobs["older"].position, 1)
        self.assertFalse(queue.waiting("light"))
        queue.jobs.pop("a")
        queue.dispatch()
        self.assertFalse(queue.waiting("older"))
        self.assertTrue(queue.waiting("urgent"))

    def test_resource_exclusion_and_safe_cancellation_before_dispatch(self):
        from toolbox.tasks import TaskEngine, TaskState
        from toolbox.tasks.scheduler import Resources

        first = Resources.for_task(Path.cwd(), "summary-upload", "run", {}, True)
        second = Resources.for_task(Path.cwd(), "private-batch-upload", "login", {}, False)
        self.assertIn("登录", first.conflict(second))
        self.assertIn("提交", first.conflict(Resources(submission=True)))
        station = Resources.for_task(Path.cwd(), "power-benefit", "run",
                                     {"guihu_selected": True, "haifeng_selected": False}, False)
        self.assertIn("单元", station.conflict(Resources(units={"归湖"})))
        self.assertFalse(station.conflict(Resources(units={"海风"})))
        engine = TaskEngine()
        release, invoked, done = threading.Event(), threading.Event(), threading.Event()
        try:
            running = engine.start_callable("protected", lambda *_: release.wait(5), cancellable=False,
                                            external_submission=True, resources=first, cooperative=True)
            waiting = engine.start_callable("waiting", lambda *_: invoked.set(), cancellable=False,
                                            resources=Resources(submission=True), level="high",
                                            external_submission=True, on_done=lambda _: done.set())
            self.assertFalse(engine.cancel(running))
            self.assertFalse(engine.queue_info(running)["pausing"])
            self.assertEqual(engine.queue_info(waiting)["queue_position"], 1)
            engine.cancel_waiting()
            self.assertTrue(done.wait(2))
            snapshot = engine.snapshot(waiting)
            self.assertEqual(snapshot.state, TaskState.CANCELLED)
            self.assertIsNone(snapshot.started_at)
            self.assertFalse(snapshot.pending_verification or invoked.is_set())
        finally:
            release.set()
            engine.shutdown()


class EventBufferTests(unittest.TestCase):
    def test_buffer_batches_events_in_order(self) -> None:
        from toolbox.tasks import EventBuffer, TaskEvent, TaskEventKind

        buffer = EventBuffer()
        for index in range(10_000):
            buffer.publish(TaskEvent("task", TaskEventKind.LOG, str(index)))
        self.assertEqual(10_000, buffer.pending_count)
        first = buffer.drain(limit=2)
        self.assertEqual(["0", "1"], [event.message for event in first])
        self.assertEqual(9_998, len(buffer.drain()))


class ProcessRunnerTests(unittest.TestCase):
    def test_cooperative_cancel_waits_for_current_step_and_cleanup(self):
        from tempfile import TemporaryDirectory
        from toolbox.tasks import CancellationToken, ProcessRunner, TaskCancelled

        program = """
import os
import time
from pathlib import Path
marker = Path(os.environ['TOOLBOX_TASK_CANCEL_FILE'])
try:
    print('ready', flush=True)
    for _ in range(200):
        if marker.exists():
            Path('completed').write_text('verified')
            raise SystemExit(130)
        time.sleep(.02)
    Path('next-step').touch()
finally:
    Path('cleaned').touch()
"""
        with TemporaryDirectory() as directory:
            root = Path(directory)
            token, runner = CancellationToken(), ProcessRunner()
            with self.assertRaises(TaskCancelled):
                runner.run([sys.executable, "-u", "-c", program], cwd=root, env=None,
                           token=token, on_output=lambda line: token.cancel() if line.strip() == "ready" else None,
                           cooperative=True)
            self.assertEqual((root / "completed").read_text(), "verified")
            self.assertTrue((root / "cleaned").is_file())
            self.assertFalse((root / "next-step").exists())
            self.assertIsNone(runner.active_process)

    @unittest.skipIf(sys.platform == "win32", "POSIX process-group permission regression; Windows uses Job Objects")
    def test_permission_denied_group_probe_does_not_replace_cancellation(self):
        import os
        import signal
        from unittest.mock import patch
        from toolbox.tasks import CancellationToken, ProcessRunner, TaskCancelled

        original_killpg = os.killpg
        signals = []
        def deny_probe(group, sig):
            signals.append(sig)
            if sig == 0:
                raise PermissionError(1, 'Operation not permitted')
            return original_killpg(group, sig)

        token, runner = CancellationToken(), ProcessRunner(terminate_timeout=.15)
        errors, ready = [], threading.Event()
        def run():
            try:
                runner.run([sys.executable, '-u', '-c',
                            'import time; print("ready", flush=True); time.sleep(30)'],
                           cwd=Path.cwd(), env=None, token=token,
                           on_output=lambda _: ready.set())
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=run)
        with patch('toolbox.tasks.process.os.killpg', side_effect=deny_probe):
            thread.start()
            try:
                self.assertTrue(ready.wait(3))
                process = runner.active_process
                token.cancel()
                thread.join(3)
                self.assertFalse(thread.is_alive())
                self.assertEqual(len(errors), 1)
                self.assertIsInstance(errors[0], TaskCancelled)
                self.assertIn(0, signals)
                self.assertIn(signal.SIGKILL, signals)
                self.assertIsNotNone(process.poll())
                self.assertIsNone(runner.active_process)
            finally:
                token.cancel()
                thread.join(3)

    def test_already_cancelled_task_never_starts_a_process(self):
        from unittest.mock import patch
        from toolbox.tasks import CancellationToken, ProcessRunner, TaskCancelled

        token = CancellationToken()
        token.cancel()
        with patch('toolbox.tasks.process.subprocess.Popen',
                   side_effect=AssertionError('cancelled task attempted to spawn')) as spawn:
            with self.assertRaises(TaskCancelled):
                ProcessRunner().run([sys.executable, '-c', 'print("unexpected")'],
                    cwd=Path.cwd(), env=None, token=token, on_output=lambda _: None)
            spawn.assert_not_called()

    @unittest.skipIf(sys.platform == "win32", "POSIX orphan/session semantics; Windows descendants tested separately")
    def test_cancel_reaps_orphans_and_children_ignoring_sigterm(self) -> None:
        import os
        import signal
        import subprocess
        import tempfile
        from toolbox.tasks import CancellationToken, ProcessRunner, TaskCancelled

        for parent_exits, ignore_term in ((True, False), (True, True), (False, True)):
            with self.subTest(parent_exits=parent_exits, ignore_term=ignore_term), tempfile.TemporaryDirectory() as directory:
                pid_file = Path(directory) / "child.pid"
                child_code = (
                    "import os,signal,time; from pathlib import Path; "
                    + ("signal.signal(signal.SIGTERM,signal.SIG_IGN); " if ignore_term else "")
                    + f"Path({str(pid_file)!r}).write_text(str(os.getpid())); time.sleep(30)"
                )
                code = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c'," + repr(child_code) + "]);"
                if not parent_exits:
                    code += "time.sleep(30)"
                token = CancellationToken()
                runner = ProcessRunner(terminate_timeout=0.15)
                errors = []
                thread = threading.Thread(target=self._run_captured, args=(runner, code, token, errors), daemon=True)
                unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
                process = None
                try:
                    thread.start()
                    deadline = time.monotonic() + 3
                    while (not pid_file.exists() or not pid_file.read_text()) and time.monotonic() < deadline:
                        time.sleep(.01)
                    self.assertTrue(pid_file.exists())
                    child_pid = int(pid_file.read_text())
                    process = runner.active_process
                    self.assertIsNotNone(process)
                    if parent_exits:
                        self.assertEqual(process.wait(timeout=3), 0)
                        self.assertTrue(thread.is_alive(), "child must still hold the output pipe")
                    token.cancel()
                    thread.join(timeout=3)
                    self.assertFalse(thread.is_alive())
                    self.assertEqual(len(errors), 1)
                    self.assertIsInstance(errors[0], TaskCancelled)
                    self.assertIsNone(runner.active_process)
                    self.assertFalse(any(t.name == f"toolbox-output-{process.pid}" for t in threading.enumerate()))
                    self.assertIsNone(unrelated.poll())
                    deadline = time.monotonic() + 2
                    while time.monotonic() < deadline:
                        try:
                            os.kill(child_pid, 0)
                        except ProcessLookupError:
                            break
                        time.sleep(.01)
                    else:
                        self.fail("owned child survived cancellation")
                finally:
                    if process is not None:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    token.cancel()
                    thread.join(timeout=3)
                    unrelated.kill()
                    unrelated.wait(timeout=3)

    @unittest.skipIf(sys.platform == "win32", "POSIX detached-session semantics; Windows retains descendants in the job")
    def test_cancel_stops_output_reader_when_detached_child_holds_pipe(self):
        import os
        import signal
        import tempfile
        from toolbox.tasks import CancellationToken, ProcessRunner, TaskCancelled

        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "detached.pid"
            code = (
                "import subprocess,sys; from pathlib import Path; "
                "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'],start_new_session=True); "
                f"Path({str(pid_file)!r}).write_text(str(p.pid))"
            )
            runner, token, errors = ProcessRunner(terminate_timeout=.15), CancellationToken(), []
            thread = threading.Thread(target=self._run_captured, args=(runner, code, token, errors), daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 3
                while (not pid_file.exists() or not pid_file.read_text()) and time.monotonic() < deadline:
                    time.sleep(.01)
                process = runner.active_process
                self.assertIsNotNone(process)
                process.wait(timeout=3)
                token.cancel()
                thread.join(timeout=3)
                self.assertFalse(thread.is_alive())
                self.assertEqual(len(errors), 1)
                self.assertIsInstance(errors[0], TaskCancelled)
                self.assertFalse(any(t.name == f"toolbox-output-{process.pid}" for t in threading.enumerate()))
                # A child which creates its own session is outside the owned group.
                os.kill(int(pid_file.read_text()), 0)
            finally:
                if pid_file.exists() and pid_file.read_text():
                    try:
                        os.killpg(int(pid_file.read_text()), signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                token.cancel()
                thread.join(timeout=3)

    def test_output_preserves_split_utf8_newlines_and_final_partial_line(self):
        from toolbox.tasks import CancellationToken, ProcessRunner
        payload = "甲\r\n乙\r末".encode("utf-8")
        code = f"import os,time; data={payload!r}; [(os.write(1,bytes([b])),time.sleep(.002)) for b in data]"
        output = []
        ProcessRunner().run([sys.executable, "-c", code], cwd=Path.cwd(), env=None,
            token=CancellationToken(), on_output=output.append)
        self.assertEqual(output, ["甲\n", "乙\n", "末"])

    def test_parallel_processes_have_isolated_input_and_cancellation(self) -> None:
        from toolbox.tasks import CancellationToken, ProcessRunner, TaskCancelled

        tokens = [CancellationToken(), CancellationToken()]
        runners = [ProcessRunner(terminate_timeout=0.5), ProcessRunner(terminate_timeout=0.5)]
        outputs: list[list[str]] = [[], []]
        results = [None, None]
        errors: list[BaseException | None] = [None, None]

        def target(index: int, delay: float) -> None:
            code = (
                "import sys,time; "
                "print('stdin-eof=' + str(sys.stdin.read() == ''), flush=True); "
                f"time.sleep({delay}); print('done', flush=True)"
            )
            try:
                results[index] = runners[index].run(
                    [sys.executable, "-c", code],
                    cwd=Path.cwd(),
                    env=None,
                    token=tokens[index],
                    on_output=outputs[index].append,
                )
            except BaseException as exc:
                errors[index] = exc

        threads = [
            threading.Thread(target=target, args=(0, 30)),
            threading.Thread(target=target, args=(1, 0.2)),
        ]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + 2
        while any(runner.active_process is None for runner in runners) and time.monotonic() < deadline:
            time.sleep(0.01)

        self.assertTrue(all(runner.active_process is not None for runner in runners))
        tokens[0].cancel()
        for thread in threads:
            thread.join(timeout=5)

        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertIsInstance(errors[0], TaskCancelled)
        self.assertIsNone(errors[1])
        self.assertIsNotNone(results[1])
        self.assertIn("stdin-eof=True\n", outputs[1])
        self.assertIn("done\n", outputs[1])

    def test_process_streams_output_and_supports_cancellation(self) -> None:
        from toolbox.tasks import CancellationToken, ProcessRunner, TaskCancelled

        output: list[str] = []
        result = ProcessRunner().run(
            [sys.executable, "-c", "print('alpha'); print('beta')"],
            cwd=Path.cwd(),
            env=None,
            token=CancellationToken(),
            on_output=output.append,
        )
        self.assertEqual(0, result.returncode)
        self.assertEqual(["alpha\n", "beta\n"], output)

        token = CancellationToken()
        runner = ProcessRunner(terminate_timeout=0.5)
        errors: list[BaseException] = []

        def target() -> None:
            try:
                runner.run(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    cwd=Path.cwd(),
                    env=None,
                    token=token,
                    on_output=lambda _line: None,
                )
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=target)
        thread.start()
        deadline = time.monotonic() + 2
        while runner.active_process is None and time.monotonic() < deadline:
            time.sleep(0.01)
        process = runner.active_process
        self.assertIsNotNone(process)
        token.cancel()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(errors[0], TaskCancelled)
        assert process is not None
        self.assertIsNotNone(process.poll())

    def test_cancellation_reaps_child_process_group(self) -> None:
        import os
        import tempfile
        from toolbox.tasks import CancellationToken, ProcessRunner, TaskCancelled

        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "child.pid"
            ready_file = pid_file.with_suffix(".ready")
            code = (
                "import subprocess,sys,time; from pathlib import Path; "
                "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); "
                f"Path({str(ready_file)!r}).write_text(str(p.pid)); "
                f"Path({str(ready_file)!r}).replace({str(pid_file)!r}); time.sleep(30)"
            )
            token = CancellationToken()
            runner = ProcessRunner(terminate_timeout=0.5)
            errors: list[BaseException] = []
            thread = threading.Thread(target=lambda: self._run_captured(runner, code, token, errors))
            thread.start()
            deadline = time.monotonic() + 2
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            child_pid = int(pid_file.read_text())
            token.cancel()
            thread.join(timeout=5)
            self.assertIsInstance(errors[0], TaskCancelled)
            from shared.common.platform import process_is_alive
            self.assertFalse(process_is_alive(child_pid))

    @staticmethod
    def _run_captured(runner, code, token, errors) -> None:
        try:
            runner.run([sys.executable, "-c", code], cwd=Path.cwd(), env=None, token=token, on_output=lambda _line: None)
        except BaseException as exc:
            errors.append(exc)


class TaskEngineTests(unittest.TestCase):
    def test_history_is_bounded_and_restores_metadata_and_safe_replay(self):
        import sqlite3
        from contextlib import closing
        from tempfile import TemporaryDirectory
        from toolbox.tasks import TaskEngine, TaskState
        from toolbox.tasks.engine import safe_replay

        with TemporaryDirectory() as directory:
            root = Path(directory)
            history, output, log = root / "task_history.sqlite3", root / "result.xlsx", root / "run.log"
            engine = TaskEngine()
            engine.configure_history(history)
            changes = []
            unsubscribe = engine.subscribe(lambda: changes.append(1))
            replay = safe_replay("market-table", "preview", {"workbook": str(output)})
            self.assertIsNone(safe_replay("market-table", "run", {"password": "abc"}))
            for index in range(55):
                finished = threading.Event()
                task = engine.start_callable(f"运行 {index}", lambda *_: output, source_page="市场表更新",
                                             log_path=log, replay=replay, on_done=lambda _: finished.set(),
                                             request=(str(index), "example-digest"))
                if index == 0:
                    oldest = task
                self.assertTrue(finished.wait(3))
                self.assertEqual(engine.snapshot(task).state, TaskState.SUCCEEDED)
            unsubscribe()
            self.assertGreaterEqual(len(changes), 55 * 3)
            self.assertEqual(len(engine.snapshots()), 50)
            with closing(sqlite3.connect(history)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM tasks").fetchone()[0], 55)
            restarted = TaskEngine()
            restarted.configure_history(history)
            self.assertEqual(len(restarted.snapshots()), 50)
            last = restarted.snapshot(task)
            self.assertEqual((last.source_page, last.outputs, last.log_path, last.replay),
                             ("市场表更新", (str(output),), str(log), replay))
            self.assertNotIn(oldest, {s.task_id for s in restarted.snapshots()})
            self.assertEqual(restarted.previous_request("0", "example-digest"), ("example-digest", oldest))
            self.assertEqual(restarted.snapshot(oldest).state, TaskState.SUCCEEDED)
            self.assertEqual(len(restarted.snapshots()), 50)

    def test_cancelling_snapshot_never_precedes_cancellation_signal(self):
        from unittest.mock import patch
        from toolbox.tasks import CancellationToken, TaskEngine, TaskState

        engine = TaskEngine()
        started, finish_worker = threading.Event(), threading.Event()
        entered_cancel, finish_cancel = threading.Event(), threading.Event()
        observed = threading.Event()
        tokens, observations = [], []

        def worker(token, _emit):
            tokens.append(token)
            started.set()
            finish_worker.wait(5)
            token.raise_if_cancelled()

        original_cancel = CancellationToken.cancel
        def delayed_cancel(token):
            entered_cancel.set()
            finish_cancel.wait(5)
            original_cancel(token)

        task_id = engine.start_callable('取消信号一致性', worker)
        self.assertTrue(started.wait(2))
        def observe():
            snapshot = engine.snapshot(task_id)
            observations.append((snapshot.state, tokens[0].cancelled))
            observed.set()

        cancel_thread = threading.Thread(target=lambda: engine.cancel(task_id))
        observer = threading.Thread(target=observe)
        try:
            with patch.object(CancellationToken, 'cancel', delayed_cancel):
                cancel_thread.start()
                self.assertTrue(entered_cancel.wait(2))
                observer.start()
                # Readers must wait until the accepted cancellation is signalled.
                self.assertFalse(observed.wait(.1))
                finish_cancel.set()
                cancel_thread.join(2)
                observer.join(2)
            self.assertEqual(observations, [(TaskState.CANCELLING, True)])
        finally:
            finish_cancel.set()
            finish_worker.set()
            cancel_thread.join(2)
            if observer.ident is not None:
                observer.join(2)
            engine.shutdown()

    def test_engine_tracks_success_cancel_and_process_output(self) -> None:
        from toolbox.tasks import TaskEngine, TaskState

        engine = TaskEngine()
        finished = threading.Event()
        task_id = engine.start_callable(
            "计算", lambda _token, _emit: 42, on_done=lambda _snapshot: finished.set()
        )
        self.assertTrue(finished.wait(2))
        self.assertEqual(TaskState.SUCCEEDED, engine.snapshot(task_id).state)
        self.assertEqual(42, engine.snapshot(task_id).result)

        started = threading.Event()
        finished.clear()

        def worker(token, _emit):
            started.set()
            while True:
                token.raise_if_cancelled()
                time.sleep(0.01)

        cancelled_id = engine.start_callable(
            "取消", worker, on_done=lambda _snapshot: finished.set()
        )
        self.assertTrue(started.wait(1))
        self.assertTrue(engine.cancel(cancelled_id))
        self.assertTrue(finished.wait(2))
        self.assertEqual(TaskState.CANCELLED, engine.snapshot(cancelled_id).state)

        lines: list[str] = []
        finished.clear()
        process_id = engine.start_process(
            "输出",
            [sys.executable, "-c", "print('line')"],
            cwd=Path.cwd(),
            env=None,
            on_output=lines.append,
            on_done=lambda _snapshot: finished.set(),
        )
        self.assertTrue(finished.wait(2))
        self.assertEqual(TaskState.SUCCEEDED, engine.snapshot(process_id).state)
        self.assertEqual(["line\n"], lines)

    def test_non_cancellable_task_rejects_cancel_and_shutdown_reports_it(self) -> None:
        from toolbox.tasks import TaskEngine, TaskState

        engine = TaskEngine()
        release = threading.Event()
        task_id = engine.start_callable(
            "写入阶段", lambda _token, _emit: release.wait(1), cancellable=False
        )
        self.assertFalse(engine.cancel(task_id))
        remaining = engine.shutdown(timeout=0.01)
        self.assertEqual((task_id,), tuple(item.task_id for item in remaining))
        release.set()

    def test_success_cannot_overwrite_accepted_cancellation(self) -> None:
        from toolbox.tasks import TaskEngine, TaskState

        engine = TaskEngine()
        for _ in range(100):
            release = threading.Event()
            task_id = engine.start_callable("竞态", lambda _token, _emit: release.wait(1))
            accepted = engine.cancel(task_id)
            release.set()
            deadline = time.monotonic() + 1
            while engine.snapshot(task_id).state in {TaskState.CREATED, TaskState.RUNNING, TaskState.CANCELLING} and time.monotonic() < deadline:
                time.sleep(0.001)
            if accepted:
                self.assertEqual(TaskState.CANCELLED, engine.snapshot(task_id).state)

    def test_completed_external_submission_keeps_result_after_cancel_race(self) -> None:
        from toolbox.tasks import TaskEngine, TaskState

        engine = TaskEngine()
        started, release, finished = threading.Event(), threading.Event(), threading.Event()

        def worker(_token, _emit):
            started.set()
            release.wait(2)
            return {"receipt": "已提交"}

        task_id = engine.start_callable(
            "外部写入", worker, on_done=lambda _snapshot: finished.set(),
            replay={"tool_id": "group-upload", "action": "run", "values": {}},
        )
        try:
            self.assertTrue(started.wait(2))
            self.assertTrue(engine.cancel(task_id))
        finally:
            release.set()
        self.assertTrue(finished.wait(2))
        snapshot = engine.snapshot(task_id)
        self.assertEqual(TaskState.SUCCEEDED, snapshot.state)
        self.assertEqual({"receipt": "已提交"}, snapshot.result)


class ErrorClassificationTests(unittest.TestCase):
    def test_errors_have_actionable_categories(self) -> None:
        from toolbox.tasks import ErrorCategory, ProcessExecutionError, classify_error

        cases = [
            (RuntimeError("登录状态已过期"), ErrorCategory.AUTHENTICATION),
            (PermissionError("locked"), ErrorCategory.PERMISSION),
            (FileNotFoundError("missing"), ErrorCategory.INPUT),
            (ProcessExecutionError(3), ErrorCategory.EXTERNAL_PROCESS),
        ]
        for exc, category in cases:
            with self.subTest(exc=exc):
                result = classify_error(exc)
                self.assertEqual(category, result.category)
                self.assertTrue(result.summary)
                self.assertTrue(result.advice)


class TaskRegistryTests(unittest.TestCase):
    def test_non_cancellable_registered_thread_blocks_shutdown_until_finished(self) -> None:
        from toolbox.runtime import TaskRegistry

        registry = TaskRegistry()
        started = threading.Event()
        release = threading.Event()

        def worker() -> None:
            started.set()
            release.wait(timeout=5)

        thread = threading.Thread(target=worker, name="external-write", daemon=True)
        registry.register_thread(thread)
        thread.start()
        self.assertTrue(started.wait(1))
        self.assertTrue(registry.has_running_tasks())

        remaining = registry.terminate_all()
        self.assertIn(thread, remaining)

        release.set()
        thread.join(timeout=2)
        self.assertFalse(registry.has_running_tasks())
        self.assertEqual((), registry.terminate_all())


class ServiceLogRefactorTests(unittest.TestCase):
    def test_snapshots_and_events_use_second_precision_and_emit_startup_log(self) -> None:
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from toolbox.service import ToolboxService, RESULT_PREFIX
        from toolbox.tasks import ProcessResult

        with TemporaryDirectory() as directory:
            workspace = Path(directory)
            service = ToolboxService(workspace)

            def fake_run(self_runner, command, *, cwd, env, token, on_output, **kwargs):
                on_output("常规输出行\n")
                on_output(RESULT_PREFIX + '{"message": "全部完成", "outputs": []}\n')
                return ProcessResult(returncode=0)

            with patch("toolbox.service.validate", return_value={}), \
                 patch("toolbox.service.ProcessRunner.run", new=fake_run):
                task_id = service.call("start", {
                    "tool_id": "online-energy",
                    "action": "run",
                    "values": {},
                    "request_id": "req-log-test-1",
                    "confirmed": True,
                })
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    snaps = service.call("tasks", {})
                    target = next((s for s in snaps if s["id"] == task_id), None)
                    if target and target["state"] == "succeeded":
                        break
                    time.sleep(0.02)
                self.assertIsNotNone(target)
                self.assertEqual(target["state"], "succeeded")
                for key in ("created_at", "started_at", "finished_at"):
                    val = target[key]
                    self.assertIsInstance(val, str)
                    self.assertEqual(len(val), 19, f"{key} should be YYYY-MM-DDTHH:MM:SS, got {val}")
                    self.assertNotIn(".", val)

                ev_resp = service.call("events", {"after": 0})
                log_events = [e for e in ev_resp["events"] if e["task_id"] == task_id and e["kind"] == "log"]
                self.assertGreaterEqual(len(log_events), 2)
                self.assertIn("任务已开始，正在准备", log_events[0]["message"])
                for ev in log_events:
                    self.assertIn("created_at", ev)
                    self.assertEqual(len(ev["created_at"]), 19)
                    self.assertNotIn(".", ev["created_at"])

                read_resp = service.call("ui.logs.read", {"task_id": task_id})
                self.assertTrue(any("任务已开始，正在准备" in line for line in read_resp["lines"]))
                self.assertTrue(any("常规输出行" in line for line in read_resp["lines"]))

    def test_ui_logs_read_redacts_and_rejects_outside_paths(self) -> None:
        from datetime import datetime
        from tempfile import TemporaryDirectory
        from toolbox.service import ToolboxService
        from toolbox.tasks.models import TaskSnapshot, TaskState
        from shared.common.storage import data_path

        with TemporaryDirectory() as directory:
            workspace = Path(directory)
            service = ToolboxService(workspace)
            logs_dir = data_path(workspace / "logs" / "runs")
            logs_dir.mkdir(parents=True, exist_ok=True)
            valid_log = logs_dir / "sample.log"
            valid_log.write_text("普通日志\npassword=super-secret-value\n", encoding="utf-8")
            outside_log = workspace / "outside.log"
            outside_log.write_text("secret", encoding="utf-8")

            service.registry._snapshots["t-valid"] = TaskSnapshot(
                task_id="t-valid",
                name="测试任务",
                state=TaskState.SUCCEEDED,
                log_path=str(valid_log),
                finished_at=datetime.now(),
            )
            service.registry._snapshots["t-outside"] = TaskSnapshot(
                task_id="t-outside",
                name="越界任务",
                state=TaskState.SUCCEEDED,
                log_path=str(outside_log),
                finished_at=datetime.now(),
            )

            res = service.call("ui.logs.read", {"task_id": "t-valid"})
            self.assertEqual(res["lines"][0], "普通日志")
            self.assertNotIn("super-secret-value", res["lines"][1])
            self.assertIn("[已隐藏]", res["lines"][1])

            with self.assertRaises(ValueError):
                service.call("ui.logs.read", {"task_id": "t-outside"})

    def test_ui_logs_save_uses_second_precision_filename(self) -> None:
        import re
        from tempfile import TemporaryDirectory
        from toolbox.service import ToolboxService

        with TemporaryDirectory() as directory:
            workspace = Path(directory)
            service = ToolboxService(workspace)
            saved1 = Path(service.call("ui.logs.save", {"tool_id": "online-energy", "text": "hello"}))
            saved2 = Path(service.call("ui.logs.save", {"tool_id": "online-energy", "text": "world"}))
            self.assertTrue(saved1.is_file())
            self.assertTrue(saved2.is_file())
            self.assertNotEqual(saved1, saved2)
            self.assertRegex(saved1.name, r"^\d{8}-\d{6}(?:-\d+)?\.log$")
            self.assertRegex(saved2.name, r"^\d{8}-\d{6}(?:-\d+)?\.log$")


if __name__ == "__main__":
    unittest.main()
