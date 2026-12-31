"""Headless application service, shared task engine and bounded event journal."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
from collections import deque
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from shared.auth.credentials import CredentialStore
from shared.common.redaction import redact
from shared.common.storage import data_path, new_run_log
from shared.common.cancellation import uses_checkpoints
from shared.auth.cli_login import ERROR_PREFIX
from shared.common.task_output import RESULT_PREFIX
from .runtime import ToolPaths, TaskRegistry, python_executable, utf8_environment
from .service_catalog import desktop_catalog
from .tool_metadata import TOOL_METADATA
from .tasks import ProcessRunner, ProcessExecutionError, TaskEvent, TaskEventKind
from .workflows import prepare_batch_review, validate
from .tasks.errors import RemoteTaskError
from .tasks.engine import safe_replay
from .tasks.models import TaskState
from .tasks.scheduler import Resources, priority

PROTOCOL_VERSION = 3


class ToolboxService:
    def __init__(self, workspace: Path, *, registry=None):
        self.paths = ToolPaths(workspace)
        self.registry = registry if registry is not None else TaskRegistry(event_capacity=2000)
        if registry is None:
            self.registry.configure_history(data_path(self.paths.workspace) / ".toolbox/task_history.sqlite3",
                                            retention_days=None)
        self.closed = threading.Event()
        self.maintenance = False
        self._lock = threading.RLock()
        self._sequence = 0
        self._journal = deque(maxlen=2000)
        self._dropped = 0
        self._tasks = {}
        self._task_actions = {}
        self._cooperative_tasks = set()
        self._requests = {}
        self._tool_names = {tool.tool_id: tool.name for tool in TOOL_METADATA}

    def collect_events(self):
        with self._lock:
            dropped = self.registry.events.dropped_count
            if dropped > self._dropped:
                self._sequence += dropped - self._dropped
                self._journal.clear()
                self._dropped = dropped
            for event in self.registry.events.drain(limit=500):
                self._sequence += 1
                self._journal.append(dict(sequence=self._sequence, task_id=event.task_id,
                    kind=event.kind.value, message=redact(event.message)[:16000], progress=event.progress,
                    created_at=event.created_at.isoformat(timespec="seconds")))

    def snapshots(self, *, archived=None):
        records = [dict(id=s.task_id, tool_id=s.tool_id or self._tasks.get(s.task_id) or (s.replay or {}).get("tool_id", ""), name=s.name,
                     action=s.action or self._task_actions.get(s.task_id) or (s.replay or {}).get("action"),
                     state=s.state.value, cancellable=s.cancellable, message=redact(s.message),
                     created_at=s.created_at.isoformat(timespec="seconds") if s.created_at else None,
                     started_at=s.started_at.isoformat(timespec="seconds") if s.started_at else None,
                     finished_at=s.finished_at.isoformat(timespec="seconds") if s.finished_at else None,
                     progress=s.progress,
                     result=s.result, outputs=s.outputs, log_path=s.log_path,
                     can_retry=archived is None and self._retry_available(s),
                     pending_verification=s.pending_verification,
                     error=redact(s.message) if s.state in {TaskState.FAILED, TaskState.CANCELLED} else None,
                     error_detail=s.error_detail)
                for s in (self.registry.snapshots() if archived is None else archived)]
        if archived is None:
            for record in records:
                if record["finished_at"] is None:
                    record.update(self.registry.queue_info(record["id"]))
                    if record.get("queue_position"):
                        record["cancellable"] = True
        return records

    def task_finished(self, snapshot, action):
        """Hook for hosts that deliver terminal-state events."""

    def start(self, params):
        with self._lock:
            if self.closed.is_set():
                raise ValueError("工具箱正在退出")
            if self.maintenance:
                raise ValueError("工具箱正在更新，请等待更新完成")
            tool_id, action = params.get("tool_id"), params.get("action", "run")
            level = params.get("priority", "normal")
            priority(level)
            request_id = params.get("request_id")
            if not isinstance(request_id, str) or not 1 <= len(request_id) <= 100:
                raise ValueError("任务缺少有效请求标识")
            # A timed-out invocation can be retried with the same id without a
            # second upload or workbook write.
            request_key = hashlib.sha256(request_id.encode()).hexdigest()
            payload = json.dumps([tool_id, action, params.get("values", {})], sort_keys=True, ensure_ascii=False)
            fingerprint = hashlib.sha256(payload.encode()).hexdigest()
            accepted = self._requests.get(request_key)
            if accepted and not any(s.task_id == accepted[1] for s in self.registry.snapshots()):
                self._requests.pop(request_key)
                accepted = None
            if not accepted:
                accepted = self.registry.previous_request(request_key, fingerprint)
            if accepted:
                previous, task_id = accepted
                if previous != fingerprint:
                    raise ValueError("同一请求标识不能用于不同参数")
                return task_id
            p = validate(self.paths, tool_id, action, params.get("values", {}))
            if any(self._tasks.get(s.task_id) == tool_id or s.source_page == self._tool_names[tool_id]
                   for s in self.registry.active_snapshots()):
                raise ValueError("该工具已有任务运行，请等待完成")
            if self.confirmation(tool_id, action, p) and params.get("confirmed") is not True:
                raise ValueError("请先确认上传、覆盖或文件归类操作")
            if tool_id == "private-batch-upload" and action == "run" and not p["batch_review"]:
                raise ValueError("请先核对上传文件并确认")
            cancellable = self.cancellable(tool_id, action, p)
            cooperative = uses_checkpoints(tool_id, action)
            log_path = new_run_log(data_path(self.paths.workspace / "logs" / "runs"))
            resources = Resources.for_task(self.paths.workspace, tool_id, action, p, not cancellable)

            def worker(token, emit):
                result = None
                first_trace = []
                trace_size = 0
                failure_detail = None
                log_failed = False
                def output(line):
                    nonlocal result, trace_size, failure_detail, log_failed
                    if line.startswith(RESULT_PREFIX):
                        try:
                            result = json.loads(line[len(RESULT_PREFIX):])
                            return
                        except ValueError:
                            pass
                    elif line.startswith(ERROR_PREFIX):
                        try:
                            incoming = json.loads(line[len(ERROR_PREFIX):])
                            if isinstance(incoming, dict) and (not failure_detail or not failure_detail.get("login_kind")):
                                failure_detail = incoming
                            return
                        except ValueError:
                            pass
                    safe_line = redact(line)
                    if not log_failed:
                        try:
                            with log_path.open("a", encoding="utf-8") as log:
                                log.write(safe_line.rstrip("\n") + "\n")
                        except OSError:
                            log_failed = True
                            emit(TaskEvent("", TaskEventKind.LOG, message="任务日志无法继续保存到磁盘。"))
                    if (first_trace or "Traceback (most recent call last)" in line) and trace_size < 16000:
                        first_trace.append(safe_line[:16000 - trace_size])
                        trace_size += len(first_trace[-1])
                    emit(TaskEvent("", TaskEventKind.LOG, message=safe_line[:16000]))
                request_path = None
                try:
                    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix="toolbox-task-", suffix=".json", delete=False) as stream:
                        request_path = Path(stream.name)
                        json.dump(dict(tool_id=tool_id, action=action, values=p), stream, ensure_ascii=False)
                    start_msg = f"任务已开始，正在准备「{self._tool_names[tool_id]}」运行环境…"
                    if not log_failed:
                        try:
                            with log_path.open("a", encoding="utf-8") as log:
                                log.write(start_msg + "\n")
                        except OSError:
                            log_failed = True
                            emit(TaskEvent("", TaskEventKind.LOG, message="任务日志无法继续保存到磁盘。"))
                    emit(TaskEvent("", TaskEventKind.LOG, message=start_msg))
                    ProcessRunner().run([python_executable(), "-u", "-B",
                        str(Path(__file__).resolve().parents[2] / "desktop/python/task_worker.py"), "--workspace", str(self.paths.workspace),
                        "--request", str(request_path)], cwd=self.paths.workspace,
                        env=utf8_environment(), token=token, on_output=output,
                        allow_browser_breakaway=tool_id == "wps-writer",
                        cooperative=cooperative)
                    if result is None:
                        raise RuntimeError("业务进程未返回完成结果，请核对日志")
                    return result
                except ProcessExecutionError as exc:
                    if getattr(exc, "error_detail", {}).get("login_kind"):
                        failure_detail = {**exc.error_detail, "tool_id": tool_id, "action": action}
                    if failure_detail:
                        failure_detail["exit_code"] = exc.returncode
                        raise RemoteTaskError(f"{exc}\n{''.join(first_trace)}".rstrip(), details=failure_detail) from exc
                    if first_trace:
                        raise RuntimeError(f"{exc}\n{''.join(first_trace)}") from exc
                    raise
                finally:
                    if request_path:
                        request_path.unlink(missing_ok=True)
            def finished(snapshot):
                self.task_finished(snapshot, action)

            task_id = self.registry.start_callable(self._tool_names[tool_id], worker, cancellable=cancellable,
                    source_page=self._tool_names[tool_id], log_path=log_path, replay=safe_replay(tool_id, action, p),
                    tool_id=tool_id, action=action, request=(request_key, fingerprint),
                    external_submission=not cancellable, resources=resources, level=level, cooperative=cooperative,
                    on_done=finished)
            self._tasks[task_id] = tool_id
            self._task_actions[task_id] = action
            if cooperative:
                self._cooperative_tasks.add(task_id)
            self._requests[request_key] = (fingerprint, task_id)
            retained = {item.task_id for item in self.registry.snapshots()}
            self._tasks = {key: value for key, value in self._tasks.items() if key in retained}
            self._task_actions = {key: value for key, value in self._task_actions.items() if key in retained}
            self._cooperative_tasks.intersection_update(retained)
            self._requests = {key: value for key, value in self._requests.items() if value[1] in retained}
            return task_id

    @staticmethod
    def _retry_available(snapshot) -> bool:
        from .page_contracts import is_external_submission

        replay = snapshot.replay or {}
        return (bool(replay) and snapshot.state in {TaskState.FAILED, TaskState.CANCELLED}
                and not snapshot.pending_verification
                and not is_external_submission(replay.get("tool_id"), replay.get("action"), replay.get("values") or {}))

    def _retry_replay(self, task_id):
        try:
            snapshot = self.registry.snapshot(task_id)
        except KeyError:
            raise ValueError("找不到该任务的运行记录。") from None
        if snapshot.state not in {TaskState.FAILED, TaskState.CANCELLED} or not snapshot.replay:
            raise ValueError("该任务没有可重试的运行参数。")
        if snapshot.replay.get("tool_id") == "wps-writer" and snapshot.replay.get("action", "run") == "run":
            raise ValueError("不能整批重试，请返回 WPS 写入工具核对各目标结果。")
        if not self._retry_available(snapshot):
            raise ValueError("请先核对目标系统中的记录，再从所属工具重新核对并提交。")
        return snapshot.replay

    def retry_request(self, task_id, *, confirmed=False):
        return dict(self._retry_replay(task_id), request_id=uuid4().hex, confirmed=confirmed)

    def retry(self, task_id, *, confirmed=False):
        return self.start(self.retry_request(task_id, confirmed=confirmed))

    def cancel_on_disconnect(self):
        self.registry.cancel_waiting()
        for task in self.registry.active_snapshots():
            if task.task_id not in self._cooperative_tasks:
                self.registry.cancel(task.task_id)

    @staticmethod
    def cancellable(tool_id, action, p):
        from .page_contracts import is_external_submission

        return not is_external_submission(tool_id, action, p)

    @staticmethod
    def confirmation(tool_id, action, p):
        if action == "login":
            return ""
        if tool_id == "private-batch-upload" and action == "run":
            return f"确认将 {len(p.get('files') or [])} 个文件上传到「{p.get('unit', '')}」？"
        if tool_id == "group-upload" and action == "run":
            return "确认上传当前选择的数据文件？"
        if tool_id == "wps-writer" and action == "run":
            from .wps_recovery import describe_write
            targets = describe_write(p)
            return "确认写入以下 WPS 目标？" + (f"\n{targets}" if targets else "")
        if tool_id == "summary-upload" and action == "run":
            return "混放的日前、实时文件会先移入六个单元文件夹。确认继续归类" + ("并上传？" if action == "run" and p["mode"] != "summary" else "？")
        if tool_id == "daily-pdf-parser" and p["mode"] != "upload" and Path(p["output_path"]).exists():
            return "输出 Excel 已存在，确认覆盖？"
        return ""

    def call(self, method, params):
        if not isinstance(params, dict):
            raise ValueError("请求参数必须是对象")
        if method.startswith("ui."):
            with self._lock:
                if self.closed.is_set():
                    raise ValueError("工具箱正在退出")
                if not hasattr(self, "_desktop_ui"):
                    from .desktop_ui import DesktopUI
                    self._desktop_ui = DesktopUI(self)
            return self._desktop_ui.call(method, params)
        if method.startswith("power_adjust."):
            return self._call_power_adjust_native(method, params)
        if method == "ping":
            return dict(protocol=PROTOCOL_VERSION, ui="headless", workspace=str(self.paths.workspace), pid=os.getpid())
        if method == "health.startup":
            from shared.common.version import application_version
            return dict(version=os.environ.get("TOOLBOX_APP_VERSION") or application_version())
        if method == "online_energy.settings":
            output = self.paths.online_energy_output_dir
            return dict(output_dir=str(output), output_exists=output.is_dir())
        if method == "catalog":
            return desktop_catalog(self.paths)
        if method == "auto_match":
            from datetime import date, timedelta
            from shared.common.dates import parse_date_input
            from . import file_rules
            tool = params.get("tool_id")
            if tool == "trade-analysis":
                return dict(files=[str(p) for p in file_rules.find_clearing_files_for_dates(date.today())])
            if tool == "report":
                day = parse_date_input(str(params.get("report_date", "")))
                result = {}
                scan = file_rules.scan_clearing_files()
                for key, target in zip(("online_workbook", "day_ahead_workbook", "daily_workbook"), (day-timedelta(days=1), day, day-timedelta(days=2))):
                    path = file_rules.find_workbook_for_day(target, scan=scan)
                    if path:
                        result[key] = str(path)
                return result
            if tool == "group-upload":
                path = file_rules.find_latest_energy_file_for_date(date.today(), self.paths.group_upload_dir)
                return dict(files=[str(path)] if path else [])
            raise ValueError("该工具不支持自动匹配")
        if method == "prepare_task":
            tool, action = params.get("tool_id"), params.get("action", "run")
            try:
                values = validate(self.paths, tool, action, params.get("values", {}))
                if tool == "private-batch-upload" and action == "run":
                    confirmation = prepare_batch_review(self.paths, values)
                    return dict(values=values, confirmation=confirmation)
            except ValueError as error:
                if params.get("field_feedback") is not True:
                    raise
                return dict(field_error=dict(field="", message=redact(str(error))))
            public_values = values
            catalog_tool = next((item for item in desktop_catalog(self.paths) if item["id"] == tool), None)
            if tool not in {"summary-upload", "power-adjust"} and catalog_tool is not None and params.get("field_feedback") is True:
                public_values = {field["key"]: values[field["key"]] for field in catalog_tool["fields"]}
            return dict(values=public_values, confirmation=self.confirmation(tool, action, values))
        if method == "start":
            return self.start(params)
        if method == "tasks":
            return self.snapshots()
        if method == "tasks.history":
            items, cursor = self.registry.history_page(params.get("filter", "all"), params.get("before", ""))
            return dict(items=self.snapshots(archived=items), next=cursor)
        if method == "tasks.maintenance":
            from .tasks.maintenance import maintain
            with self._lock:
                result = maintain(data_path(self.paths.workspace), params, backend="python")
                self.registry.forget_archived(result.pop("removed"))
            return result
        if method == "events":
            self.collect_events()
            cursor = params.get("after", 0)
            if type(cursor) is not int or cursor < 0:
                raise ValueError("事件游标无效")
            with self._lock:
                oldest = self._journal[0]["sequence"] if self._journal else self._sequence + 1
                return dict(cursor=self._sequence, truncated=cursor < oldest - 1,
                            pending=self.registry.events.pending_count,
                            events=[e for e in self._journal if e["sequence"] > cursor])
        if method == "task.priority":
            return self.registry.reprioritize(str(params.get("task_id", "")), params.get("priority"))
        if method == "cancel":
            return self.registry.cancel(str(params.get("task_id", "")))
        if method == "retry":
            return self.retry(str(params.get("task_id", "")), confirmed=params.get("confirmed") is True)
        if method == "task.retry":
            with self._lock:
                task_id = str(params.get("task_id", ""))
                replay = self._retry_replay(task_id)
                return dict(tool_id=replay["tool_id"], action=replay.get("action", "run"), values=replay.get("values", {}))
        if method == "wps.recovery":
            from .wps_recovery import recovery_view
            return recovery_view(self.paths, params["config"])
        if method == "wps.review":
            from .wps_recovery import finish_pending, write_lock
            with self._lock:
                if any(self._tasks.get(s.task_id) == "wps-writer" for s in self.registry.active_snapshots()):
                    raise ValueError("写入任务尚未结束。")
                if params.get("reviewed") is not True:
                    raise ValueError("请先核对在线表格。")
                with write_lock(self.paths):
                    finish_pending(self.paths, params.get("revision"))
                return True
        if method == "credentials.get":
            saved = CredentialStore(self.paths.workspace).load()
            return dict(username=saved.get("username", ""), configured=bool(saved.get("password")))
        if method == "credentials.save":
            store = CredentialStore(self.paths.workspace)
            store.save(params.get("username", ""), params.get("password") or store.load().get("password", ""))
            return True
        if method == "credentials.verify":
            from shared.auth.qingneng_login import LoginError, verify_credentials

            saved = CredentialStore(self.paths.workspace).load()
            if not saved.get("username") or not saved.get("password"):
                raise ValueError("请先在右侧凭据区填写账号和密码。")
            try:
                verify_credentials(saved["username"], saved["password"])
            except LoginError as error:
                return dict(valid=False, kind=error.kind, message=str(error))
            return dict(valid=True)
        if method == "wps.get":
            path = data_path(self.paths.wps_writer_dir) / "wps_excel_to_kdocs_config.json"
            if not path.is_file():
                path = self.paths.wps_writer_dir / "wps_excel_to_kdocs_config.defaults.json"
            from shared.wps.config import normalize_runtime_config
            raw = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
            raw.setdefault("browser_mode", "managed_cdp")
            return normalize_runtime_config(raw)
        if method == "wps.save":
            config = params.get("config")
            if not isinstance(config, dict) or not isinstance(config.get("configs"), list):
                raise ValueError("WPS 配置格式无效")
            from shared.auth.credentials import write_private_json
            write_private_json(data_path(self.paths.wps_writer_dir) / "wps_excel_to_kdocs_config.json", config)
            return True
        if method in {"wps.import", "wps.export"}:
            from shared.wps.config import load_config_export, save_config_export
            path = Path(str(params.get("path", ""))).expanduser()
            if path.suffix.lower() != ".json":
                raise ValueError("请选择 JSON 配置文件")
            if method == "wps.import":
                return load_config_export(path)
            if path.exists() and params.get("overwrite") is not True:
                raise ValueError("输出文件已存在，请选择新的文件名")
            save_config_export(path, params["config"])
            return True
        if method == "diagnostics":
            from .diagnostics import diagnose_environment
            report = diagnose_environment(self.paths)
            return dict(ok=report.ok, summary=report.summary())
        if method in {"activate", "prepare_update", "abort_update"}:
            with self._lock:
                if method == "prepare_update":
                    if self.registry.has_running_tasks():
                        raise ValueError("请等待正在运行的任务完成后更新")
                    self.maintenance = True
                elif method == "abort_update":
                    self.maintenance = False
            return True
        if method in {"request_close", "shutdown", "installer_close", "finish_update"}:
            with self._lock:
                active = self.registry.active_snapshots()
                if active and (method != "shutdown" or params.get("cancel") is not True):
                    raise ValueError("仍有任务运行，请先结束任务或确认取消")
                if any(not s.cancellable and not self.registry.queue_info(s.task_id).get("queue_position") for s in active):
                    raise ValueError("仍有不可安全中断的写入任务，请等待完成")
                if self.registry.terminate_all():
                    raise ValueError("后台任务尚未退出，请稍后重试")
                if hasattr(self, "_desktop_ui"):
                    self._desktop_ui.close()
                self._close_power_adjust_native()
                self.closed.set()
                return True
        raise ValueError("不支持的服务操作")

    def _call_power_adjust_native(self, method, params):
        import subprocess
        from shared.common.platform import hide_console_kwargs
        with self._lock:
            proc = getattr(self, "_pa_proc", None)
            if proc is None or proc.poll() is not None:
                exe = self.paths.workspace / "core" / "bin" / "toolbox-service.exe"
                if not exe.is_file():
                    raise ValueError("未找到 toolbox-service.exe，请先构建原生服务以使用功率调整助手。")
                proc = subprocess.Popen(
                    [str(exe), "--workspace", str(self.paths.workspace), "--python", python_executable()],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    cwd=str(self.paths.workspace),
                    env=utf8_environment(),
                    **hide_console_kwargs(),
                )
                ready = proc.stdout.readline()
                if not ready:
                    proc.terminate()
                    raise ValueError("功率调整助手原生内核启动失败")
                self._pa_proc = proc
            req = json.dumps({"id": "pa", "method": method, "params": params}, ensure_ascii=False)
            proc.stdin.write(req + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            if not line:
                self._close_power_adjust_native()
                raise ValueError("功率调整助手原生内核连接中断")
            reply = json.loads(line)
            if "error" in reply and reply["error"]:
                raise ValueError(reply["error"])
            return reply.get("result")

    def _close_power_adjust_native(self):
        proc = getattr(self, "_pa_proc", None)
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
                proc.wait(timeout=3)
            except Exception:
                proc.terminate()
            self._pa_proc = None
