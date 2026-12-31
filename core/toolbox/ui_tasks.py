"""Capture native form values on the UI thread; execute business work remotely.

The existing pages, callbacks, dialogs and task widgets remain authoritative for
presentation. This adapter never runs their business closures in desktop mode.
"""
from __future__ import annotations
import json
import queue
import threading
import time
from pathlib import Path
from uuid import uuid4
from shared.common.task_output import STRUCTURED_TOOLS, TaskOutput
from .page_contracts import PAGE_BINDINGS
from .tool_contracts import TOOL_CONTRACTS
from .runtime import TaskRegistry
from .tasks import CancellationToken, TaskCancelled
from .tasks.errors import RemoteTaskError

WPS_QUEUE_WAIT_SECONDS = 30


class BusinessClient:
    def __init__(self, send):
        self.send = send
        self._lock = threading.Lock()
        self._pending = {}

    def accept(self, response):
        with self._lock:
            target = self._pending.get(response.get("rpc_reply"))
        if target is not None:
            try:
                target.put_nowait(response)
            except queue.Full:
                pass

    def disconnected(self):
        with self._lock:
            for target in self._pending.values():
                try:
                    target.put_nowait(dict(error="应用管理进程已断开；请核对任务结果后重新启动。"))
                except queue.Full:
                    pass

    def call(self, method, params=None):
        request_id = uuid4().hex
        target = queue.Queue(maxsize=1)
        with self._lock:
            self._pending[request_id] = target
        try:
            self.send(dict(rpc=dict(id=request_id, method=method, params=params or {})))
            try:
                response = target.get(timeout=35)
            except queue.Empty:
                raise RuntimeError("后台响应超时；写入或上传不会自动重试，请先核对结果。") from None
            if "error" in response:
                raise RemoteTaskError(response["error"], details=response.get("error_detail"))
            return response.get("result")
        finally:
            with self._lock:
                self._pending.pop(request_id, None)


def page_request(page, action):
    tool_id = getattr(page, "tool_id", None)
    if tool_id not in PAGE_BINDINGS:
        raise ValueError(f"该页面尚未注册业务服务：{tool_id}")
    get = lambda key: getattr(page, key).get()
    # Read every Tk variable here, before the worker thread is started.
    values = {}
    for key in PAGE_BINDINGS[tool_id].fields:
        variable = getattr(page, key, None)
        if variable is None:
            continue
        values[key] = get(key)
    if tool_id in {"section-analysis", "trade-analysis"}:
        values["files"] = [str(p) for p in page.files]
    if tool_id in {"group-upload", "private-batch-upload"}:
        values["files"] = [str(p) for p in page.selected_paths]
    if tool_id == "spot-price":
        for key, label in (("guihu", "归湖"), ("tuolian", "鮀莲"), ("haifeng", "海风")):
            values[key + "_workbook"] = page.station_workbooks[label].get()
            values[key + "_selected"] = page.selected_stations[label].get()
    if tool_id == "power-benefit":
        for index, key in enumerate(("guihu", "tuolian", "haifeng")):
            values[key + "_workbook"] = page.workbooks[index].get()
            values[key + "_selected"] = page.selected[index].get()
    contract = TOOL_CONTRACTS.get(tool_id)
    if contract is not None:
        if action not in {key for key, _ in contract.actions}:
            raise ValueError(f"未知工具操作：{tool_id}/{action}")
        contract.normalize(action, values, from_page=True)
    if tool_id == "guangdong-price" and action in {"update", "predict"}:
        if action == "predict":
            values["master_workbook"] = page.prediction_input.get()
            values["prediction_output_dir"] = str(page.resolve_business_path(values["prediction_output_dir"]))
        values["master_workbook"] = str(page.resolve_business_path(values["master_workbook"]))
    if action == "login":
        values = {}
    return tool_id, values


class RemoteTaskRegistry(TaskRegistry):
    remote_business = True
    def __init__(self, client):
        super().__init__()
        self.client = client
        self._request_ids = {}
        self._request_lock = threading.Lock()
        self._wps_operation_lock = threading.Lock()

    def execute_remote(self, tool_id, action, values, token, log):
        token.raise_if_cancelled()
        # Original page dialogs already confirm operations requiring confirmation.
        fingerprint = json.dumps([tool_id, action, values], sort_keys=True, ensure_ascii=False)
        with self._request_lock:
            request_id = self._request_ids.setdefault(fingerprint, uuid4().hex)
        task_id = self.client.call("start", dict(tool_id=tool_id, action=action, values=values,
                                   request_id=request_id, confirmed=True))
        cursor = 0
        cancelled = False
        first_trace = []
        trace_size = 0
        def consume_events():
            nonlocal cursor, trace_size
            batch = self.client.call("events", dict(after=cursor))
            cursor = batch["cursor"]
            for event in batch["events"]:
                if event["task_id"] == task_id and event["kind"] == "log":
                    message = event["message"]
                    log(message.rstrip("\n"))
                    if (first_trace or "Traceback (most recent call last)" in message) and trace_size < 16000:
                        first_trace.append(message[:16000 - trace_size])
                        trace_size += len(first_trace[-1])
            return batch.get("pending", 0)
        while True:
            if token.cancelled and not cancelled:
                self.client.call("cancel", dict(task_id=task_id))
                cancelled = True
            consume_events()
            snapshot = next(t for t in self.client.call("tasks") if t["id"] == task_id)
            if snapshot["state"] in {"succeeded", "cancelled", "failed"}:
                # Collect output emitted between the last event read and the
                # terminal snapshot, including any remaining bounded batches.
                while consume_events():
                    pass
            if snapshot["state"] == "succeeded":
                with self._request_lock:
                    self._request_ids.pop(fingerprint, None)
                return snapshot["result"]
            if snapshot["state"] == "cancelled":
                with self._request_lock:
                    self._request_ids.pop(fingerprint, None)
                raise TaskCancelled("任务已取消")
            if snapshot["state"] == "failed":
                with self._request_lock:
                    self._request_ids.pop(fingerprint, None)
                raise RemoteTaskError(snapshot["error"] or "业务任务失败", "".join(first_trace), details=snapshot.get("error_detail"))
            time.sleep(0.15)

    def prepare_page_worker(self, page, status, *, command=None, process=False, action="run", request=None):
        # tool_id 由页面类声明，字段清单以 page_contracts.PageBinding 为唯一来源；
        # 这里再抄一份字段表就会在新增开关时静默漏传（服务模式收不到该参数）。
        tool_id, values = request if request is not None else page_request(page, action)

        def worker(token):
            result = self.execute_remote(tool_id, action, values, token, page.append_log)
            if action in {"run", "preview"} and tool_id in STRUCTURED_TOOLS:
                return TaskOutput.from_result(result)
            if process:
                return 0
            if tool_id == "trade-analysis":
                return TaskOutput.from_result(result)
            if tool_id == "guangdong-price":
                return {k: Path(v) for k, v in result.get("values", {}).items()}
            if tool_id == "summary-upload":
                page._remote_missing = tuple(result.get("missing", []))
                return Path(result["outputs"][0]) if result.get("outputs") else None
            return result
        worker._remote_business = True
        return worker

    def wps_action(self, action, config, indexes, log, *, operation=None, token=None):
        token = token if token is not None else CancellationToken()
        values = dict(config=json.dumps(config, ensure_ascii=False),
                      selected_indexes=",".join(str(i + 1) for i in indexes) or "1", operation=json.dumps(operation or {}))
        # Login checks, document reads and writes share the dedicated browser.
        # Queue them before submission; the service's exclusion remains intact.
        if not self._wps_operation_lock.acquire(blocking=False):
            log("正在等待其他 WPS 操作完成…")
            deadline = time.monotonic() + WPS_QUEUE_WAIT_SECONDS
            while True:
                token.raise_if_cancelled()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(
                        f"等待其他 WPS 操作超过 {WPS_QUEUE_WAIT_SECONDS:g} 秒，原任务仍在运行，本次操作尚未提交。"
                        "请等待原任务结束并核对表格结果，不要重复点击写入。"
                    )
                if self._wps_operation_lock.acquire(timeout=min(0.1, remaining)):
                    break
        try:
            token.raise_if_cancelled()
            return self.execute_remote("wps-writer", action, values, token, log)
        finally:
            self._wps_operation_lock.release()

    def wps_read(self, method, arguments, log):
        return self.wps_action("inspect", {}, [], log, operation=dict(method=method, arguments=arguments))
