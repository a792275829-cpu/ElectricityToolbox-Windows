"""Crash recovery and metadata boundaries using only disposable workspaces."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import threading
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from toolbox.tasks import TaskEngine, TaskSnapshot, TaskState
from toolbox.tasks.errors import RemoteTaskError
from toolbox.tasks.history import TaskHistory

TOOLBOX_TEST_TAGS = ()


class TaskHistoryTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "task_history.sqlite3"

    def engine(self):
        engine = TaskEngine()
        engine.configure_history(self.path)
        self.addCleanup(engine.shutdown)
        return engine

    def test_crash_is_reported_once_without_replay_or_automatic_restart(self):
        # Exit after the running transition, without teardown or a terminal event.
        script = """
import os, sys, threading
from pathlib import Path
sys.path.insert(0, str(Path.cwd() / '电力工具箱'))
from toolbox.tasks import TaskEngine
engine = TaskEngine()
engine.configure_history(Path(sys.argv[1]))
engine.start_callable("test", lambda *_: os._exit(17), tool_id="private-batch-upload",
                      action="run", replay=dict(tool_id="private-batch-upload", action="run", values={}))
threading.Event().wait(5)
"""
        result = subprocess.run([sys.executable, "-B", "-c", script, str(self.path)],
                                cwd=Path(__file__).resolve().parents[2], timeout=15)
        self.assertEqual(result.returncode, 17)
        recovered, = self.engine().snapshots()
        self.assertEqual(recovered.state, TaskState.FAILED)
        self.assertEqual(recovered.error_detail["code"], "interrupted")
        self.assertEqual(recovered.tool_id, "private-batch-upload")
        self.assertLessEqual(recovered.created_at, recovered.started_at)
        self.assertTrue(recovered.pending_verification)
        self.assertIsNone(recovered.replay)
        self.assertFalse(recovered.cancellable)
        self.assertEqual(self.engine().snapshots(), (recovered,))

    def test_abandoned_queue_entry_needs_no_server_verification(self):
        history = TaskHistory(self.path)
        history.load()
        history.save(TaskSnapshot(task_id="waiting", name="test", cancellable=False))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE tasks SET owner_pid=NULL WHERE task_id='waiting'")
        record, = history.load()
        self.assertEqual(record.state, TaskState.CANCELLED)
        self.assertIsNone(record.started_at)
        self.assertFalse(record.pending_verification)
        self.assertIsNone(record.replay)

    def test_live_owner_is_not_recovered_during_execution_or_cancellation(self):
        engine = self.engine()
        ready, finish, done = threading.Event(), threading.Event(), threading.Event()

        def worker(token, emit):
            ready.set()
            finish.wait(5)

        task_id = engine.start_callable("test", worker, on_done=lambda _: done.set())
        try:
            self.assertTrue(ready.wait(3))
            self.assertFalse(self.engine().snapshots())
            self.assertTrue(engine.cancel(task_id))
            with closing(sqlite3.connect(self.path)) as db:
                self.assertEqual(db.execute("SELECT state FROM tasks").fetchone()[0], "cancelling")
            self.assertFalse(self.engine().snapshots())
        finally:
            finish.set()
        self.assertTrue(done.wait(3))
        self.assertEqual(self.engine().snapshot(task_id).state, TaskState.CANCELLED)

    def test_import_once_filter_sensitive_fields_and_keep_unresolved(self):
        old_path = self.path.with_suffix(".json")
        old = (datetime.now() - timedelta(days=200)).isoformat()
        base = dict(task_id="old", name="test", state="failed", finished_at=old)
        rows = [None, {}, base, dict(base, task_id="check", pending_verification=True),
                dict(base, task_id="new", finished_at=datetime.now().isoformat(), message="token=synthetic",
                     replay=dict(tool_id="online-energy", action="run", values={"cookies": ["synthetic"]}))]
        old_path.write_text(json.dumps(rows), encoding="utf-8")
        engine = self.engine()
        self.assertEqual([s.task_id for s in engine.snapshots()], ["check", "new"])
        self.assertIsNone(engine.snapshot("new").replay)
        self.assertNotIn(b"synthetic", self.path.read_bytes())
        self.assertEqual(json.loads(old_path.read_text(encoding="utf-8")), rows)
        old_path.write_text(json.dumps([dict(rows[-1], task_id="newer")]), encoding="utf-8")
        self.assertEqual(self.engine().snapshots(), engine.snapshots())

    def test_remote_failure_preserves_only_safe_protocol_fields(self):
        def worker(*_):
            raise RemoteTaskError("token=synthetic", details={
                "code": "network", "stage": "login", "login_kind": "network",
                "message": "password=synthetic", "unexpected": "synthetic", "exit_code": 3})

        engine = self.engine()
        done = threading.Event()
        task_id = engine.start_callable("test", worker, on_done=lambda _: done.set(),
                                        tool_id="online-energy", action="run")
        self.assertTrue(done.wait(3))
        restored = self.engine().snapshot(task_id)
        self.assertEqual(restored.error_detail, engine.snapshot(task_id).error_detail)
        self.assertEqual(restored.error_detail["code"], "network")
        self.assertEqual(restored.error_detail["tool_id"], "online-energy")
        self.assertNotIn("unexpected", restored.error_detail)
        self.assertNotIn(b"synthetic", self.path.read_bytes())

    def test_storage_failure_cannot_start_worker_or_leave_phantom_task(self):
        engine = self.engine()
        started = threading.Event()
        with patch.object(TaskHistory, "save", side_effect=sqlite3.OperationalError("full")):
            with self.assertRaisesRegex(RuntimeError, "任务记录"):
                engine.start_callable("test", lambda *_: started.set())
        self.assertFalse(started.is_set())
        self.assertFalse(engine.snapshots())

    def test_invalid_transitions_never_reopen_terminal_tasks(self):
        created = TaskSnapshot("task", "test")
        with self.assertRaises(ValueError):
            created.transition(TaskState.SUCCEEDED)
        finished = created.transition(TaskState.RUNNING).transition(TaskState.SUCCEEDED)
        with self.assertRaises(ValueError):
            finished.transition(TaskState.RUNNING)
