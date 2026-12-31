"""Isolate optional business dependencies and own their subprocess lifecycle."""
from __future__ import annotations
import argparse
import json
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "core")]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--request", type=Path)
    source.add_argument("--request-stdin", action="store_true")
    args = parser.parse_args()
    from toolbox.runtime import ToolPaths
    from toolbox.workflows import execute
    from shared.common.cancellation import CANCEL_EXIT_CODE, TaskCancelled, checkpoint
    from shared.auth.cli_login import ERROR_PREFIX
    from shared.common.task_output import RESULT_PREFIX
    request = json.load(sys.stdin) if args.request_stdin else json.loads(args.request.read_text(encoding="utf-8"))
    print("运行环境已就绪，正在执行任务…", flush=True)
    from shared.native.excel import excel_session
    try:
        checkpoint()
        with excel_session():
            result = execute(ToolPaths(args.workspace), request["tool_id"], request["action"], request["values"])
    except TaskCancelled as exc:
        print(str(exc), flush=True)
        return CANCEL_EXIT_CODE
    except Exception as exc:
        from toolbox.tasks.errors import error_detail

        detail = error_detail(exc, tool_id=request["tool_id"], action=request["action"])
        print(ERROR_PREFIX + json.dumps(detail, ensure_ascii=False), flush=True)
        raise
    print(RESULT_PREFIX + json.dumps(result, ensure_ascii=False, default=str), flush=True)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(1)
