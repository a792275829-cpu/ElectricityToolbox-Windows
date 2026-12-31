"""Stateful desktop adapter. Only the Rust parent owns tasks and history."""
from __future__ import annotations
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "core")]


def adapter(workspace):
    from toolbox.runtime import TaskRegistry
    from toolbox.service import ToolboxService
    return ToolboxService(workspace, registry=TaskRegistry(event_capacity=2000))


def dispatch(workspace, method, params, *, service=None):
    from toolbox.runtime import ToolPaths, python_executable
    from toolbox.workflows import validate
    from shared.common.cancellation import uses_checkpoints
    service = service or adapter(workspace)
    if method == "__prepare_start":
        # Older protocol-3 hosts still need launcher metadata and __new_log.
        # New hosts use only the business values and confirmation text here.
        tool, action = params.get("tool_id"), params.get("action", "run")
        values = validate(ToolPaths(workspace), tool, action, params.get("values", {}))
        cancellable = service.cancellable(tool, action, values)
        return dict(values=values, confirmation=service.confirmation(tool, action, values),
                    name=service._tool_names[tool], cancellable=cancellable,
                    cooperative=uses_checkpoints(tool, action),
                    python=python_executable(), worker=str(ROOT / "desktop/python/task_worker.py"))
    if method == "__new_log":
        from shared.common.storage import data_path, new_run_log
        return str(new_run_log(data_path(service.paths.workspace / "logs" / "runs")))
    if method == "tasks.maintenance":
        from toolbox.tasks.maintenance import maintain
        return maintain(Path(params["data_root"]), params, backend="rust")
    if method in {"start", "tasks", "events", "cancel", "retry", "task.retry", "shutdown", "request_close", "installer_close"}:
        raise ValueError("任务控制必须由 Rust 服务执行")
    return service.call(method, params)


def read_local(workspace, method, params):
    from toolbox.file_rules import read_market_report_date, read_pdf_date

    if method == "ui.daily.date":
        from toolbox.runtime import ToolPaths
        return read_pdf_date(params["path"], ToolPaths(workspace).daily_pdf_parser_dir)
    if method == "ui.market.report_date":
        return read_market_report_date(params.get("path"))
    raise ValueError("本地只读进程不支持该操作")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--local-read", action="store_true")
    args = parser.parse_args()
    # Reserve stdout for transport even when an engine emits diagnostics.
    output = sys.stdout
    sys.stdout = sys.stderr
    service = None if args.local_read else adapter(args.workspace)
    try:
        for line in sys.stdin if args.serve else [sys.stdin.read()]:
            try:
                request = json.loads(line)
                method, params = request["method"], request.get("params", {})
                if args.local_read:
                    result = read_local(args.workspace, method, params)
                else:
                    result = dispatch(args.workspace, method, params, service=service)
                row = dict(result=result)
            except Exception as exc:
                from shared.common.redaction import redact
                row = dict(error=redact(str(exc)))
            output.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
            output.flush()
    finally:
        if hasattr(service, "_desktop_ui"):
            service._desktop_ui.close()


if __name__ == "__main__":
    main()
