"""Time protocol-3 startup, validation, matching and desktop helpers on disposable data."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

ROOT = Path(__file__).resolve().parents[2]
SERVICE = ROOT / "电力工具箱/bin/toolbox-service.exe"


def measure(engine: str, workspace: Path) -> dict[str, float]:
    if engine == "rust":
        # Fail on any accidental dependency on the Python adapter.
        command = [SERVICE, "--code-root", ROOT, "--python", workspace / "missing-python.exe"]
    else:
        command = [sys.executable, "-B", ROOT / "desktop/python/service_bridge.py"]
    env = dict(os.environ, USERPROFILE=str(workspace), TOOLBOX_DATA_ROOT=str(workspace),
               TOOLBOX_CODE_ROOT=str(workspace), TOOLBOX_APP_VERSION="1.2.3",
               PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    start = perf_counter()
    with subprocess.Popen([*command, "--workspace", workspace], env=env, cwd=workspace,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          text=True, encoding="utf-8", creationflags=subprocess.CREATE_NO_WINDOW) as proc:
        def call(method, **params):
            proc.stdin.write(json.dumps(dict(method=method, id=1, params=params)) + "\n")
            proc.stdin.flush()
            for line in proc.stdout:
                item = json.loads(line)
                if item.get("id") == 1:
                    if "error" in item:
                        raise RuntimeError(f"{engine} {method} failed")
                    return item["result"]
            raise RuntimeError(f"{engine} closed during {method}")

        try:
            boot = call("ui.bootstrap")
            call("tasks")
            call("wps.get")
            call("events", after=0)
            times = {"startup_ms": (perf_counter() - start) * 1000}
            if len(boot["catalog"]) != 16:
                raise RuntimeError("Unexpected tool catalog")
            for method, params, count in [
                ("prepare_task", dict(tool_id="online-energy",
                                      values=dict(start_date="20260101", end_date="20260102")), 50),
                ("ui.report.match", dict(report_date="2026.11.23"), 10),
                ("ui.local.sheets", dict(path=str(workspace / "样例.xlsx")), 10),
                ("ui.market.report_date", dict(path=str(workspace / "样例.xlsx")), 10),
                ("ui.market.preview", dict(date="2026-11-23",
                    data={"day_ahead": {"load": {"value": 105, "comparison": 90}}}), 10),
                ("ui.diagnostics", dict(path=str(workspace / "样例.xlsx")), 10),
            ]:
                samples = []
                for _ in range(count + 1):
                    start = perf_counter()
                    result = call(method, **params)
                    samples.append(1000 * (perf_counter() - start))
                    if method == "ui.report.match" and len(result["matched"]) != 3:
                        raise RuntimeError("Incomplete date match")
                    if method == "prepare_task" and result["values"]["end_date"] != "2026-01-02":
                        raise RuntimeError("Date normalization failed")
                    if method == "ui.local.sheets" and result != ["新快报", "计算", "汇总"]:
                        raise RuntimeError("Sheet order changed")
                    if method == "ui.market.report_date" and result != "2026-11-23":
                        raise RuntimeError("Unexpected report date")
                    if method == "ui.market.preview" and result["data"]["report_date"] != "2026-11-23":
                        raise RuntimeError("Market preview date changed")
                    if method == "ui.diagnostics" and result["issues"]:
                        raise RuntimeError("Sample workbook failed permission probe")
                times[method + "_ms"] = median(samples[1:])
                if method == "ui.market.report_date":
                    times["report_date_first_ms"] = samples[0]
            call("shutdown", cancel=True)
            if proc.wait(timeout=10):
                raise RuntimeError(f"{engine} shutdown failed")
            return times
        finally:
            if proc.poll() is None:
                proc.kill()


def benchmark(repeats: int):
    from openpyxl import Workbook

    samples = {"python": [], "rust": []}
    for index in range(repeats):
        for engine in (reversed(samples) if index % 2 else samples):
            with TemporaryDirectory(prefix="toolbox-bench-") as temp:
                workspace = Path(temp).resolve()
                downloads = workspace / "Downloads"
                downloads.mkdir()
                for i in range(500):
                    (downloads / f"节点{i}-出清情况2026.11.{i % 28 + 1}.xlsx").touch()
                book = Workbook(write_only=True)
                for name in ("新快报", "计算", "汇总"):
                    sheet = book.create_sheet(name)
                    for row in range(1000):
                        first = "2026-11-23" if name == "新快报" and row == 5 else row
                        sheet.append([first, name, row / 100])
                book.save(workspace / "样例.xlsx")
                book.close()
                samples[engine].append(measure(engine, workspace))
    return {engine: {key: round(median(s[key] for s in rows), 3) for key in rows[0]}
            for engine, rows in samples.items()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    print(json.dumps(benchmark(args.repeats), indent=2))
