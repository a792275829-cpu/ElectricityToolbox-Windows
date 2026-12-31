"""Exercise a Windows payload in a fresh, isolated managed workspace."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
from queue import Empty, Queue
import subprocess
import tempfile
import threading
import time
from uuid import uuid4


@contextmanager
def protocol(command, *, cwd, env):
    process = subprocess.Popen(
        command, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        text=True, encoding="utf-8",
    )
    messages = Queue()

    def collect():
        try:
            for line in process.stdout:
                messages.put(json.loads(line))
        except (UnicodeError, ValueError) as exc:
            messages.put(exc)
        finally:
            messages.put(None)

    reader = threading.Thread(target=collect, daemon=True)
    reader.start()

    def read():
        try:
            value = messages.get(timeout=45)
        except Empty:
            raise TimeoutError(f"等待进程响应超时：{command[0]}") from None
        if isinstance(value, Exception):
            raise value
        if value is None:
            raise RuntimeError(f"进程未返回预期响应：{command[0]}")
        return value

    def send(value):
        process.stdin.write(json.dumps(value, ensure_ascii=False) + "\n")
        process.stdin.flush()

    try:
        yield read, send
        if process.wait(timeout=15):
            raise RuntimeError(f"进程退出码 {process.returncode}：{command[0]}")
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        reader.join(timeout=5)
        process.stdin.close()
        process.stdout.close()


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def smoke(payload: Path, *, gpui_exe: Path | None = None):
    runtime = payload / "runtime"
    python = runtime / "python/python.exe"
    manifest = json.loads((payload / "manifest.json").read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix="toolbox-payload-") as directory:
        home = Path(directory)
        app = home / "app"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTHON", "TOOLBOX_"))}
        if gpui_exe is not None:
            require((gpui_exe.parent / "payload").resolve() == payload,
                    "GPUI 可执行文件必须与待验 payload 同级")
            result = subprocess.run(
                [gpui_exe, "--isolated", "--isolated-home", home / "gpui", "--smoke"], cwd=home, env=env,
                capture_output=True, text=True, encoding="utf-8", timeout=180,
            )
            require(result.returncode == 0, result.stderr or "GPUI 冒烟启动失败")
            # The host emits this only after checking the RPC protocol and the complete tool list.
            require("GPUI_SMOKE=OK" in result.stdout.splitlines(), f"GPUI 冒烟输出缺失：{result.stdout}")
        env.update(
            PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1",
            TOOLBOX_APP_HOME=str(home), TOOLBOX_APP_VERSION=manifest["version"],
            TOOLBOX_CODE_ROOT=str(app), TOOLBOX_DATA_ROOT=str(home / "data"),
            TOOLBOX_PYTHON=str(python), TOOLBOX_NODE=str(runtime / "node/node.exe"),
            TOOLBOX_INSTALLED="1", TOOLBOX_PORTABLE="1", TOOLBOX_XLSX_BACKEND="rust",
            PLAYWRIGHT_BROWSERS_PATH=str(runtime / "ms-playwright"),
        )
        subprocess.run([python, "-I", "-X", "utf8", "-B", payload / "bootstrap/prepare_workspace.py", payload, home, "--managed"],
                       cwd=home, env=env, timeout=180, check=True)
        installed = json.loads((home / "state/installed.json").read_text(encoding="utf-8"))
        require(installed["build"] == manifest["build"], "隔离工作区未安装当前载荷")

        source, output = home / "输入.xlsx", home / "回读.xlsx"
        workbook_probe = """
import shutil
import sys
from pathlib import Path
from openpyxl import Workbook, load_workbook

source, output = map(Path, sys.argv[1:3])
sys.path.insert(0, str(Path.cwd()))
from shared.native.write import save_workbook
from modules.upload.wps_writer import wps_operations

if 'tkinter' in sys.modules:
    raise RuntimeError('WPS 后台操作导入了 Tk')
book = Workbook()
sheet = book.active
sheet.title = '来源'
sheet.append([0, '验证样本', None])
sheet['A1'].number_format = '0.0%'
sheet['B1'].number_format = '@'
book.save(source)
book.close()
shutil.copyfile(source, output)
book = load_workbook(output)
book.active['A1'] = 0.125
save_workbook(book, output)
book.close()
for path, expected in ((source, 0), (output, 0.125)):
    with_book = load_workbook(path, read_only=True, data_only=True)
    try:
        row = next(with_book['来源'].iter_rows(min_row=1, max_row=1, max_col=3))
        actual = [(cell.value, cell.number_format if cell.value is not None else None) for cell in row]
        if actual != [(expected, '0.0%'), ('验证样本', '@'), (None, None)]:
            raise RuntimeError(f'工作簿回读失败：{path.name} {actual!r}')
    finally:
        with_book.close()
"""
        subprocess.run([python, "-I", "-X", "utf8", "-B", "-c", workbook_probe, source, output], cwd=app, env=env,
                       timeout=60, check=True)

        service = [app / "core/bin/toolbox-service.exe", "--workspace", app, "--code-root", app,
                   "--python", python]
        ui = [python, "-u", "-B", app / "desktop/python/native_bridge.py", "--workspace", app, "--remote-business"]
        with protocol(service, cwd=app, env=env) as (read_service, send_service):
            ready = read_service()["event"]
            require(ready["kind"] == "service-ready" and ready["engine"] == "rust" and ready["protocol"] == 3,
                    "Rust 服务未按协议 3 就绪")

            def call(method, params=None):
                request = uuid4().hex
                send_service(dict(id=request, method=method, params=params or {}))
                response = read_service()
                require(response.get("id") == request and "error" not in response, f"{method}：{response}")
                return response["result"]

            with ExitStack() as ui_stack:
                if gpui_exe is None:
                    read_ui, send_ui = ui_stack.enter_context(protocol(ui, cwd=app, env=env))
                    hello = read_ui()["rpc"]
                    handshake = call(hello["method"], hello["params"])
                    require(handshake["protocol"] == 3, "服务协议版本与界面不符")
                    send_ui(dict(rpc_reply=hello["id"], result=handshake))
                    require(read_ui()["event"]["kind"] == "native-ready", "Tk 桥接启动失败")
                    send_ui(dict(id="smoke", method="ping"))
                    identity = read_ui()["result"]
                    require(identity["ui"] == "original-tk" and Path(identity["workspace"]).resolve() == app.resolve(),
                            "Tk 桥接工作区错误")
                config = dict(configs=[dict(
                    name="隔离验收", local_file=str(output), kdocs_url="https://www.kdocs.cn/l/smoke",
                    regions=[dict(source_sheet="来源", source_start="A1", source_end="A1",
                                  target_sheet="目标", target_start="B2", target_end="B2")],
                )])
                task_id = call("start", dict(tool_id="wps-writer", action="preview", request_id=uuid4().hex,
                                              values=dict(config=json.dumps(config, ensure_ascii=False))))
                deadline = time.monotonic() + 45
                while True:
                    task = next(task for task in call("tasks") if task["id"] == task_id)
                    if task["state"] not in {"created", "running", "cancelling"}:
                        break
                    require(time.monotonic() < deadline, "WPS 载荷预览超时")
                    time.sleep(0.1)
                require(task["state"] == "succeeded", f"WPS 载荷预览失败：{task}")
                (region,) = task["result"]["regions"]
                require(region["range"] == "B2:B2" and region["values"] == [[0.125]],
                        f"WPS 预览回读失败：{region}")
                if gpui_exe is None:
                    send_ui(dict(id="close", method="request_close"))
                    require(read_ui().get("result") is True, "Tk 桥接退出请求失败")
                    require(read_ui()["event"]["kind"] == "native-closed", "Tk 桥接未完成退出")
            call("shutdown")
    print("WINDOWS_PAYLOAD_SMOKE=OK")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("payload", type=Path)
    parser.add_argument("--gpui-exe", type=Path, help="与 payload 同级的隔离 GPUI 主程序")
    args = parser.parse_args()
    smoke(args.payload.resolve(), gpui_exe=args.gpui_exe.resolve() if args.gpui_exe else None)
