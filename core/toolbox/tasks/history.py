"""Local task journal. No worker payloads, credentials, or raw exception objects."""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from collections.abc import Mapping
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from shared.common.platform import process_is_alive
from shared.common.redaction import redact
from ..page_contracts import is_external_submission
from .errors import normalize_detail
from .models import ACTIVE_STATES, TaskSnapshot, TaskState

HISTORY_LIMIT = 50
_logger = logging.getLogger(__name__)


def safe_replay(tool_id, action, values):
    if action in {"login", "status", "inspect"} or tool_id in {"wps-writer", "private-batch-upload"}:
        return None

    def sensitive(value):
        if isinstance(value, Mapping):
            return any(str(key).lower() in {"cookie", "cookies", "authorization", "auth_state", "api_key"}
                       or redact(f'{key}="value"') != f'{key}="value"' or sensitive(item)
                       for key, item in value.items())
        if isinstance(value, (list, tuple)):
            return any(map(sensitive, value))
        return isinstance(value, str) and value != redact(value)

    if sensitive(values):
        return None
    return dict(tool_id=tool_id, action=action, values=json.loads(json.dumps(values, ensure_ascii=False)))


def _replay(raw):
    if not isinstance(raw, dict):
        return None
    tool, action, values = raw.get("tool_id"), raw.get("action", "run"), raw.get("values")
    if not isinstance(tool, str) or not isinstance(action, str) or not isinstance(values, dict):
        return None
    if is_external_submission(tool, action, values):
        return None
    return safe_replay(tool, action, values)


def _metadata(task):
    # Only finished, repeatable operations need input values for a manual retry.
    return json.dumps(dict(
        name=redact(task.name), tool_id=task.tool_id, action=task.action,
        source_page=redact(task.source_page) if task.source_page else None,
        created_at=task.created_at.isoformat() if task.created_at else None,
        started_at=task.started_at.isoformat() if task.started_at else None,
        not_started=task.state is TaskState.CREATED and task.started_at is None,
        message=redact(task.message)[:4000],
        error_detail=normalize_detail(task.error_detail) if task.error_detail else None,
        outputs=[redact(path) for path in task.outputs],
        warnings=[redact(value) for value in task.warnings],
        log_path=redact(task.log_path) if task.log_path else None,
        replay=_replay(task.replay) if task.finished_at and not task.pending_verification else None,
    ), ensure_ascii=False)


def _restore(record):
    def timestamp(key):
        value = record.get(key)
        if not value:
            return None
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone().replace(tzinfo=None) if stamp.tzinfo else stamp

    def strings(key):
        items = record.get(key)
        return tuple(v for v in items if isinstance(v, str)) if isinstance(items, list) else ()

    task_id, name = record["task_id"], record["name"]
    state = TaskState(record["state"])
    finished = timestamp("finished_at")
    if not isinstance(task_id, str) or not task_id or not isinstance(name, str) or not finished or state in ACTIVE_STATES:
        raise ValueError("无效任务历史")
    raw = record.get("replay")
    raw = raw if isinstance(raw, dict) else {}
    detail = record.get("error_detail")
    return TaskSnapshot(
        task_id=task_id, name=redact(name), state=state, cancellable=False,
        tool_id=redact(str(record.get("tool_id") or raw.get("tool_id") or "")),
        action=redact(str(record.get("action") or raw.get("action") or "")),
        created_at=timestamp("created_at"), started_at=timestamp("started_at"), finished_at=finished,
        message=redact(str(record.get("message") or "")), outputs=strings("outputs"), warnings=strings("warnings"),
        source_page=record.get("source_page") if isinstance(record.get("source_page"), str) else None,
        log_path=record.get("log_path") if isinstance(record.get("log_path"), str) else None,
        pending_verification=bool(record.get("pending_verification")),
        replay=_replay(raw) if not record.get("pending_verification") else None,
        error_detail=normalize_detail(detail) if isinstance(detail, dict) else None,
    )


def _from_row(row):
    task_id, state, finished, pending, data = row
    meta = json.loads(data)
    if not isinstance(meta, dict):
        raise ValueError("无效任务历史")
    meta.update(task_id=task_id, state=state, finished_at=finished, pending_verification=pending)
    return _restore(meta)


class TaskHistory:
    def __init__(self, path: Path):
        self.path = path.with_suffix(".sqlite3") if path.suffix == ".json" else path

    @contextmanager
    def _transaction(self, *, initialize=False):
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not initialize and db.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise ValueError("任务历史版本不受支持")
            yield db

    def load(self, retention_days=180):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction(initialize=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                db.execute("""CREATE TABLE tasks (
                    task_id TEXT PRIMARY KEY, state TEXT NOT NULL, owner_pid INTEGER,
                    finished_at TEXT, pending_verification INTEGER NOT NULL,
                    metadata TEXT NOT NULL, request_key TEXT UNIQUE, request_digest TEXT
                )""")
                db.execute("CREATE INDEX tasks_finished ON tasks(finished_at)")
                self._import_legacy(db)
                db.execute("PRAGMA user_version = 1")
            elif version != 1:
                raise ValueError("任务历史版本不受支持")
            self._recover(db)
            if retention_days is not None:
                cutoff = datetime.now() - timedelta(days=retention_days)
                db.execute("DELETE FROM tasks WHERE finished_at < ? AND pending_verification = 0",
                           (cutoff.isoformat(),))
            rows = db.execute("""SELECT task_id, state, finished_at, pending_verification, metadata
                FROM tasks WHERE finished_at IS NOT NULL ORDER BY finished_at DESC, rowid DESC LIMIT ?""",
                              (HISTORY_LIMIT,)).fetchall()
        snapshots = []
        for row in reversed(rows):
            try:
                snapshots.append(_from_row(row))
            except (ValueError, TypeError, KeyError):
                _logger.warning("已跳过无效的任务历史记录")
        return snapshots

    def _import_legacy(self, db):
        try:
            records = json.loads(self.path.with_suffix(".json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except ValueError:
            _logger.warning("旧任务历史格式异常，已保留原文件")
            return
        if not isinstance(records, list):
            return
        for record in records:
            try:
                task = _restore(record)
                db.execute("""INSERT OR IGNORE INTO tasks
                    (task_id, state, finished_at, pending_verification, metadata) VALUES (?, ?, ?, ?, ?)""",
                           (task.task_id, task.state.value, task.finished_at.isoformat(),
                            task.pending_verification, _metadata(task)))
            except (ValueError, TypeError, KeyError):
                _logger.warning("已跳过无效的旧任务记录")

    @staticmethod
    def _recover(db):
        rows = db.execute("SELECT task_id, owner_pid, metadata FROM tasks WHERE finished_at IS NULL").fetchall()
        for task_id, owner, data in rows:
            if owner and process_is_alive(owner):
                continue
            try:
                meta = json.loads(data)
                if not isinstance(meta, dict):
                    raise ValueError
            except (ValueError, TypeError):
                meta = dict(name="中断任务")
            if meta.get("not_started") is True:
                meta.update(message="服务退出时任务尚未启动，已取消排队。", replay=None)
                db.execute("""UPDATE tasks SET state='cancelled', owner_pid=NULL, finished_at=?,
                              pending_verification=0, metadata=? WHERE task_id=?""",
                           (datetime.now().isoformat(), json.dumps(meta, ensure_ascii=False), task_id))
                continue
            meta.update(message="上次任务意外中断，结果尚未确认。请先核对输出文件或目标系统。", replay=None,
                        error_detail=dict(code="interrupted", stage="recovery",
                                          tool_id=meta.get("tool_id"), action=meta.get("action")))
            # Protocol 3 clients already understand failed. Never replay an orphan.
            db.execute("""UPDATE tasks SET state='failed', owner_pid=NULL, finished_at=?,
                          pending_verification=1, metadata=? WHERE task_id=?""",
                       (datetime.now().isoformat(), json.dumps(meta, ensure_ascii=False), task_id))

    def page(self, category, before):
        predicates = {
            "all": "1",
            "attention": "(state='failed' OR pending_verification=1)",
            "pending": "pending_verification=1",
            "succeeded": "state='succeeded' AND pending_verification=0",
            "cancelled": "state='cancelled' AND pending_verification=0",
            "unsuccessful": "(state!='succeeded' OR pending_verification=1)",
        }
        if not isinstance(category, str) or category not in predicates:
            raise ValueError("任务筛选条件无效")
        if not isinstance(before, str):
            raise ValueError("任务游标无效")
        bound = "AND (finished_at,rowid) < (SELECT finished_at,rowid FROM tasks WHERE task_id=?)" if before else ""
        with closing(sqlite3.connect(self.path, timeout=2)) as db:
            rows = db.execute(f"""SELECT task_id,state,finished_at,pending_verification,metadata
                FROM tasks WHERE finished_at IS NOT NULL AND {predicates[category]} {bound}
                ORDER BY finished_at DESC,rowid DESC LIMIT 26""", (before,) if before else ()).fetchall()
        items = []
        for row in rows[:25]:
            try:
                items.append(_from_row(row))
            except (ValueError, TypeError, KeyError):
                _logger.warning("已跳过无效的任务记录")
        return items, rows[24][0] if len(rows) > 25 else None

    def log_path(self, task_id):
        with closing(sqlite3.connect(self.path, timeout=2)) as db:
            row = db.execute("""SELECT task_id,state,finished_at,pending_verification,metadata
                FROM tasks WHERE task_id=? AND finished_at IS NOT NULL""", (task_id,)).fetchone()
        return _from_row(row).log_path if row else None

    def lookup(self, request_key):
        with closing(sqlite3.connect(self.path, timeout=2)) as db:
            row = db.execute("""SELECT request_digest, task_id, state, finished_at, pending_verification, metadata
                                FROM tasks WHERE request_key=?""", (request_key,)).fetchone()
        if not row:
            return None
        if row[3] is None:
            raise RuntimeError("该请求已有服务接收，请先核对原任务状态。")
        return row[0], _from_row(row[1:])

    def save(self, task, request=None):
        with self._transaction() as db:
            if task.state is TaskState.CREATED:
                if request and db.execute("""SELECT 1 FROM tasks WHERE finished_at IS NULL
                        AND (owner_pid IS NOT ? OR json_extract(metadata,'$.tool_id')=?) LIMIT 1""",
                        (os.getpid(), task.tool_id)).fetchone():
                    raise RuntimeError("已有任务在其他服务或同一工具中运行，请等待完成")
                db.execute("""INSERT INTO tasks
                    (task_id, state, owner_pid, pending_verification, metadata, request_key, request_digest)
                    VALUES (?, ?, ?, 0, ?, ?, ?)""",
                           (task.task_id, task.state.value, os.getpid(), _metadata(task), *(request or (None, None))))
            else:
                db.execute("""UPDATE tasks SET state=?, owner_pid=?, finished_at=?, pending_verification=?,
                              metadata=? WHERE task_id=?""",
                           (task.state.value, None if task.finished_at else os.getpid(),
                            task.finished_at.isoformat() if task.finished_at else None,
                            task.pending_verification, _metadata(task), task.task_id))
