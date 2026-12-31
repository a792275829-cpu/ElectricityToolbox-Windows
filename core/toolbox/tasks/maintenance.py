"""Local task retention and a shareable, aggregate-only support report."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import tempfile
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from .errors import ErrorCategory

DEFAULTS = dict(history_days=180, success_log_days=7, failure_log_days=30, upload_days=365)
TERMINAL = {"succeeded", "failed", "cancelled"}
STATES = TERMINAL | {"created", "running", "cancelling"}
RUN_LOG = re.compile(r"[0-9]{8}_[0-9]{6}_[a-f0-9]{8}\.log", re.ASCII)


def policy(value):
    if (not isinstance(value, dict) or set(value) != set(DEFAULTS)
            or any(type(days) is not int or not 1 <= days <= 36500 for days in value.values())):
        raise ValueError("保留天数须为 1 至 36500 的整数。")
    if value["history_days"] < max(value["success_log_days"], value["failure_log_days"]):
        raise ValueError("任务记录保留天数须覆盖成功和失败日志的保留天数。")
    return value


def _plain(path, check):
    info = path.lstat()
    if (not check(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("维护目录或文件类型异常。")
    return info


def _load(path, default):
    try:
        _plain(path, stat.S_ISREG)
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def _write(path, value):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".maintenance-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _stamp(raw):
    try:
        value = datetime.fromisoformat(raw)
        return value.astimezone().replace(tzinfo=None) if value.tzinfo else value
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _log_key(raw):
    if isinstance(raw, str) and raw and Path(raw).is_absolute():
        try:
            return os.path.normcase(str(Path(raw).resolve()))
        except (OSError, ValueError, RuntimeError):
            return None
    return None


def _remove_log(root, raw, cutoff):
    target = Path(raw)
    if not RUN_LOG.fullmatch(target.name):
        return False
    runs = root / "logs" / "runs"
    try:
        if target.parent.resolve(strict=True) != runs:
            return False
        for directory in (runs.parent, runs):
            _plain(directory, stat.S_ISDIR)
        target = runs / target.name
        info = _plain(target, stat.S_ISREG)
        if info.st_nlink != 1 or info.st_mtime >= cutoff.timestamp():
            raise ValueError("日志仍需保留。")
        target.unlink()
        return True
    except FileNotFoundError:
        return False


def _rows(db):
    rows = []
    for task_id, state, pending, owner, finished, raw in db.execute(
        "SELECT task_id,state,pending_verification,owner_pid,finished_at,metadata FROM tasks"
    ):
        try:
            metadata = json.loads(raw)
        except (ValueError, TypeError):
            metadata = None
        rows.append((task_id, state, pending, owner, _stamp(finished), metadata))
    return rows


def _cleanup(db, root, rows, settings, now):
    result = dict(at=now.isoformat(timespec="seconds"), history=0, logs=0, skipped=0)
    removed = []
    valid = all(isinstance(row[-1], dict) for row in rows)
    references = Counter(_log_key(row[-1].get("log_path")) for row in rows
                         if isinstance(row[-1], dict))
    history_cutoff = now - timedelta(days=settings["history_days"])
    for task_id, state, pending, owner, finished, meta in rows:
        if pending != 0 or owner is not None or state not in TERMINAL or finished is None:
            continue
        log_days = settings["success_log_days" if state == "succeeded" else "failure_log_days"]
        log_cutoff = now - timedelta(days=log_days)
        if finished >= log_cutoff:
            continue
        if not isinstance(meta, dict):
            result["skipped"] += 1
            continue
        raw = meta.get("log_path")
        if raw:
            key = _log_key(raw)
            if not valid or key is None or references[key] != 1:
                result["skipped"] += 1
                continue
            try:
                result["logs"] += _remove_log(root, raw, log_cutoff)
            except (OSError, ValueError):
                result["skipped"] += 1
                continue
        if finished < history_cutoff:
            db.execute("DELETE FROM tasks WHERE task_id=?", (task_id,))
            removed.append(task_id)
    result["history"] = len(removed)
    return result, removed


def _summary(rows, now):
    cutoff = now - timedelta(days=30)
    counts = dict(active=0, pending=0, succeeded=0, failed=0, cancelled=0)
    errors = Counter()
    for _, state, pending, _, finished, meta in rows:
        if pending == 1:
            counts["pending"] += 1
            continue
        if state in STATES - TERMINAL and finished is None:
            counts["active"] += 1
        if state not in TERMINAL or finished is None or finished < cutoff:
            continue
        counts[state] += 1
        if state == "failed":
            detail = meta.get("error_detail") if isinstance(meta, dict) else None
            try:
                code = ErrorCategory(detail.get("code") if isinstance(detail, dict) else None)
            except ValueError:
                code = ErrorCategory.UNKNOWN
            errors[code.value] += 1
    return dict(counts=counts, failure_categories=dict(errors))


def maintain(root, params, *, backend, now=None):
    """Serialize cleanup against task writers and other desktop instances via SQLite."""
    action = params.get("action", "status")
    if action not in ("status", "auto", "save", "clean", "export"):
        raise ValueError("未知的任务维护操作。")
    changed = policy(params.get("policy")) if action == "save" else None
    now = now or datetime.now()
    try:
        root = root.resolve(strict=True)
        directory = root / ".toolbox"
        database = directory / "task_history.sqlite3"
        settings_path = directory / "task-retention.json"
        _plain(directory, stat.S_ISDIR)
        _plain(database, stat.S_ISREG)
        with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, timeout=2)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise ValueError("任务历史版本不受支持。")
            invalid = False
            try:
                settings = policy(_load(settings_path, DEFAULTS)) if changed is None else changed
            except ValueError:
                settings = DEFAULTS
                invalid = True
            if changed is not None:
                _write(settings_path, changed)
            db.execute("""CREATE TABLE IF NOT EXISTS task_cleanup (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                at TEXT NOT NULL, history INTEGER NOT NULL, logs INTEGER NOT NULL, skipped INTEGER NOT NULL
            )""")
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT at,history,logs,skipped FROM task_cleanup WHERE singleton=1").fetchone()
            last = (dict(row) if row is not None and all(type(row[k]) is int and row[k] >= 0
                    for k in ("history", "logs", "skipped")) else None)
            stamp = _stamp(last["at"]) if last else None
            if stamp is None:
                last = None
            elif last:
                last["at"] = stamp.isoformat(timespec="seconds")
            rows = _rows(db)
            removed = []
            cleaned = False
            due = action == "clean" or (action == "auto" and
                                       (stamp is None or now.date() != stamp.date()))
            # Keep the long filesystem pass out of workers' short SQLite write window.
            deferred = due and any(owner is not None and finished is None
                                   for _, _, _, owner, finished, _ in rows)
            if due and not deferred and not invalid:
                last, removed = _cleanup(db, root, rows, settings, now)
                cleaned = True
                db.execute("INSERT OR REPLACE INTO task_cleanup VALUES (1,:at,:history,:logs,:skipped)", last)
                rows = _rows(db)
            result = dict(policy=settings, invalid_policy=invalid, last_cleanup=last, **_summary(rows, now))
            if action == "export":
                report = directory / "diagnostics"
                report.mkdir(exist_ok=True)
                _plain(report, stat.S_ISDIR)
                file = report / f"task-diagnostics-{now:%Y%m%d-%H%M%S}-{uuid4().hex[:8]}.json"
                _write(file, dict(schema=1, backend=backend, generated_at=now.isoformat(timespec="seconds"),
                                  terminal_window_days=30, **result))
                result["path"] = str(file)
            return dict(result, cleaned=cleaned, deferred=deferred, removed=removed)
    except (OSError, sqlite3.Error):
        raise ValueError("无法维护任务记录，请检查磁盘空间、目录权限或稍后重试。") from None
