"""Offline paired P1 benchmarks. Use benchmark_forecast.py --snapshot before editing."""
import argparse
from datetime import date, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch
from zipfile import ZipFile

from openpyxl import load_workbook
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "core")]
from toolbox.runtime import load_module
from shared.native.excel import excel_session, native_binary
from shared.native.domain import invoke


def verify_book(path):
    book = load_workbook(path, data_only=False)
    try:
        sheet = book["汇总"]
        if book.sheetnames != ["汇总"] or sheet.max_row != 215 or sheet.max_column != 8:
            raise AssertionError("incorrect layout")
        def signature(cell):
            return (cell.value, cell.data_type, cell.number_format, cell.font.bold,
                    cell.alignment.horizontal, cell.alignment.vertical, cell.alignment.shrinkToFit,
                    cell.fill.fgColor.value, tuple(getattr(cell.border, k).style
                    for k in ("left", "right", "top", "bottom")))
        return (sorted(map(str, sheet.merged_cells.ranges)),
                [(k, d.width) for k, d in sheet.column_dimensions.items()],
                [[signature(cell) for cell in row] for row in sheet.rows])
    finally:
        book.close()


def run(args, tmp):
    inputs = {}
    start = date(2026, 10, 2)
    base = args.baseline_dir
    variants = {}
    for key in ("before", "after"):
        old = key == "before"
        online = load_module("bench_online_" + key, (base if old else ROOT / "modules/collectors/online_energy") / "export_online_energy.py")
        wind = load_module("bench_wind_" + key, (base if old else ROOT / "modules/collectors/wind_forecast") / "wind_forecast_screenshot.py")
        wind.SCRIPT_DIR = ROOT / "modules/collectors/wind_forecast"
        variants[key] = online, wind, base / "toolbox-price-xlsx.exe" if old else native_binary()
    variants["styles"] = variants["after"]
    for d in range(31):
        day = start + timedelta(days=d)
        inputs[day.isoformat()] = [
            dict(company=c, unit=f"#{u}", time=f"{h:02d}:00",
                 onlineEle=None if h == 5 else (u * h + d) / 7,
                 **(dict(planDate=str(day + timedelta(days=1)),
                         planEle=None if h == 0 else h + .37) if c == "清远" else {}))
            for c in online.COMPANY_DISPLAY_ORDER for u in range(1, 5) for h in range(24)]
    pictures = []
    for d in range(7):
        rows = []
        for i in range(7):
            hours = tuple(float((h * 173 + i * 5 + d) % 420) if h % 5 else 0. for h in range(24))
            rows.append(wind.ForecastRow(str(start + timedelta(days=d+i)), sum(hours), sum(hours)/24, hours))
        pictures.append(rows)
    result, refs, checked = {}, {}, {}
    sizes = {}
    for cycle in range(args.repeats + 1):
        order = ["before", "styles", "after"]
        for key in (order[::-1] if cycle % 2 else order):
            app, wind, exe = variants[key]
            out = tmp / key
            with patch.dict(os.environ, TOOLBOX_NATIVE_BINARY=str(exe),
                            TOOLBOX_DOMAIN_BACKEND="rust", TOOLBOX_XLSX_BACKEND="python" if key == "styles" else "rust",
                            TOOLBOX_EXCEL_SESSION="session"), excel_session(cache=False):
                invoke("forecast", "baseline", {"shift": 0, "values": [1]})
                for count in (7, 31):
                    t = perf_counter()
                    paths = [app.save_excel(day, inputs[day], out) for day in list(inputs)[:count]]
                    elapsed = (perf_counter() - t) * 1000
                    if cycle:
                        result.setdefault(f"online_{count}", {}).setdefault(key, []).append(elapsed)
                    for path in paths:
                        with ZipFile(path) as z:
                            digest = sha256(b"".join(z.read(n) for n in (
                                "xl/workbook.xml", "xl/styles.xml", "xl/worksheets/sheet1.xml"))).digest()
                        if digest not in checked:
                            checked[digest] = verify_book(path)
                        if checked[digest] != refs.setdefault(path.name, checked[digest]):
                            raise AssertionError(f"workbook parity {path.name}")
                if key == "styles":
                    continue
                t = perf_counter()
                paths = [wind.render_table_png(rows, out / f"{i}.png") for i, rows in enumerate(pictures)]
                elapsed = (perf_counter() - t) * 1000
                if cycle:
                    result.setdefault("wind_7", {}).setdefault(key, []).append(elapsed)
                sizes[key] = sum(path.stat().st_size for path in paths)
                for path in paths:
                    with Image.open(path) as image:
                        pixels = (image.mode, image.size, sha256(image.tobytes()).hexdigest())
                        if pixels != refs.setdefault(path.name, pixels):
                            raise AssertionError("PNG pixel mismatch")
                    if key == "after" and args.preview and path.name == "6.png":
                        args.preview.parent.mkdir(parents=True, exist_ok=True)
                        args.preview.write_bytes(path.read_bytes())
            print(cycle, key, "verified", flush=True)
    for name, data in result.items():
        data["median_ms"] = {k: median(v) for k, v in data.items()}
        print(name, data["median_ms"])
    return dict(stages=result, repeats=args.repeats, warmup=1, png_bytes=sizes,
                workbooks=31, images=7, parity="exact cells, formats, merges and RGB pixels")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-dir", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--preview", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory() as tmp, patch.dict(os.environ, TOOLBOX_DATA_ROOT=tmp):
        results = run(args, Path(tmp))
    args.output.write_text(json.dumps(results, indent=2), encoding="utf-8")
