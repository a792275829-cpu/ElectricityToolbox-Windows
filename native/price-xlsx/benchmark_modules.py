"""Offline stage probes for the 15 other tools. Run benchmark_forecast.py separately.

Run from a source checkout with the test fixtures available. All inputs are
synthetic and all writes are confined to a disposable directory. No login or post.
"""
from __future__ import annotations

import argparse
from datetime import date, timedelta
import json
import os
from pathlib import Path
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from openpyxl import Workbook, load_workbook
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / p) for p in ("", "core", "core/tests")]

from toolbox.runtime import load_module
from shared.native.excel import excel_session


def private_batch(folder, repeats):
    module = ROOT / "modules/upload/private_batch_upload/scripts/batch-recovery.mjs"
    files = []
    for index in range(12):
        path = folder / f"example{index}.csv"
        path.write_bytes(b"1,2,3,4\n" * 65536)
        files.append(str(path))
    ledger = folder / "ledger"
    ledger.mkdir()
    script = """
    const {reviewBatch} = await import(process.argv[1]);
    const args = JSON.parse(process.argv[2]);
    const samples = [];
    for(let i=0; i<=args.repeats; i++) {
      const start = performance.now();
      const plan = await reviewBatch(args);
      if (plan.review.count !== 12) throw Error('unexpected batch size');
      if(i) samples.push(performance.now()-start);
    }
    console.log(JSON.stringify(samples));
    """
    args = dict(paths=files, directory=str(ledger), date="2026-01-02",
                scope="synthetic", repeats=repeats)
    return json.loads(subprocess.check_output(
        ["node", "--input-type=module", "-e", script, module.as_uri(), json.dumps(args)]))


def compare_report(source, baseline, repeats):
    """Use the same sheet and compare every value, type and row boundary."""
    from shared.native.excel import native_binary
    from shared.native.domain import invoke

    script = "generate_red_marked_report.py"
    variants = {
        "before": (load_module("probe_before", baseline / script), baseline / "toolbox-price-xlsx.exe"),
        "after": (load_module("probe_after", ROOT / "modules/reports/daily_report/scripts" / script),
                  native_binary()),
    }
    result = {"before": [], "after": []}
    expected = None
    name = "2026年市场情况"
    for i in range(repeats + 1):
        for key in (("after", "before") if i % 2 else ("before", "after")):
            app, binary = variants[key]
            with (patch.dict(os.environ, TOOLBOX_NATIVE_BINARY=str(binary), TOOLBOX_XLSX_BACKEND="rust",
                             TOOLBOX_DOMAIN_BACKEND="rust"), excel_session(cache=False)):
                invoke("forecast", "baseline", {"shift": 0, "values": [1]})
                start = perf_counter()
                snapshot = app._ClearingWorkbookSnapshot(source)
                snapshot[name].cell(7, 6)
                elapsed = (perf_counter() - start) * 1000
                rows = snapshot._sheets[name]
                actual = (snapshot.sheetnames, snapshot._widths, rows, [[type(v) for v in row] for row in rows])
                if expected is None:
                    expected = actual
                elif actual != expected:
                    raise AssertionError("snapshot values or types changed")
                if i:
                    result[key].append(elapsed)
    result["before_ms"] = median(result["before"])
    result["after_ms"] = median(result["after"])
    result["speedup"] = result["before_ms"] / result["after_ms"]
    result["saved_ms"] = result["before_ms"] - result["after_ms"]
    return result


def run(folder, repeats):
    import test_native_p0_migrations as p0
    import test_native_p1_round21 as p1

    results = {}

    def record(tool, samples):
        results[tool] = {"samples_ms": samples, "median_ms": median(samples)}
        print(tool, round(median(samples), 2), flush=True)

    def measure(tool, task):
        task()
        samples = []
        for _ in range(repeats):
            start = perf_counter()
            task()
            samples.append((perf_counter() - start) * 1000)
        record(tool, samples)

    online = load_module("probe_online", ROOT / "modules/collectors/online_energy/export_online_energy.py")
    rows = [dict(company=c, unit=f"#{u}", time=f"{h:02d}:00", onlineEle=3.5)
            for c in online.COMPANY_DISPLAY_ORDER for u in range(1, 5) for h in range(24)]
    measure("online-energy", lambda: online.save_excel("2026-01-02", rows, folder))
    book = load_workbook(online.save_excel("2026-01-02", rows, folder))
    try:
        if book.sheetnames != ["汇总"] or book.active["A3"].value != 3.5:
            raise AssertionError("online-energy readback")
    finally:
        book.close()

    wind = load_module("probe_wind", ROOT / "modules/collectors/wind_forecast/wind_forecast_screenshot.py")
    forecast = [wind.ForecastRow(f"2026-01-0{i}", 24., 1., (1.,) * 24) for i in range(1, 8)]
    measure("wind-forecast", lambda: wind.render_table_png(forecast, folder / "sample.png"))

    market = load_module("probe_market", ROOT / "modules/collectors/market_table/update_market_table.py")
    source = folder / "market.xlsx"
    book = Workbook()
    book.active.title = "2026年市场情况"
    labels = {"B1": "日前", "V1": "日前市场", "AH1": "实际", "BB1": "实时市场",
              "BF2": "发电侧结算", "BR2": "用户侧结算", "BR3": "市场用户总用电量"}
    costs = {"B1": "汕头", "N1": "火电成本", "AA2": "总台数", "AB2": "煤机台数",
             "AC2": "气机台数", "AE2": "检修容量"}
    start = date(2026, 1, 1)
    for sheet, headers in [(book.active, labels), (book.create_sheet("2026年运行方式及成本"), costs)]:
        for key, value in headers.items():
            sheet[key] = value
        for i in range(365):
            sheet.append([start + timedelta(days=i), *range(1, 70)])
    book.save(source)
    measure("market-table", lambda: market.validate_workbook_headers(source, range(2026, 2027)))

    spot = load_module("probe_spot", ROOT / "modules/collectors/spot_price/update_spot_prices.py")
    path = folder / "spot.xlsx"
    book = Workbook()
    book.active.title = spot.DAY_AHEAD_SHEET
    for sheet in (book.active, book.create_sheet(spot.REAL_TIME_SHEET)):
        sheet.append(["日期", *map(str, range(24))])
        for i in range(365):
            sheet.append([start + timedelta(days=i), *range(24)])
    book.save(path)
    target = spot.TargetSpec("归湖", path, ("tenant",), ("unit",))
    prices = {date(2026, 12, 31): tuple(100. + h for h in range(24))}
    daily = spot.TargetPrices(target=target, tenant_name="tenant", unit_id="u1",
                              unit_name="unit", day_ahead=prices, real_time=prices)

    def prepare():
        prepared = spot.prepare_workbook(daily, overwrite=True)
        try:
            spot.verify_workbook(prepared.temporary, prepared.expectations, prepared.date_expectations)
        finally:
            prepared.temporary.unlink(missing_ok=True)

    original = path.read_bytes()
    measure("spot-price", prepare)
    if original != path.read_bytes():
        raise AssertionError("source changed")

    tx = load_module("probe_transaction", ROOT / "modules/collectors/transaction_info/update_transaction_info.py")
    book = Workbook()
    book.active.title = tx.SHEET_NAME
    for i in range(180):
        for j, name in enumerate(("统调", "B类", "西电", "A类", "地方电", "粤港联络线")):
            day = start + timedelta(days=i)
            book.active.append([None, None, day if j == 0 else None, name,
                                *([None] * 4 if j == 2 else [1, 2, 3, 4]), None,
                                day - timedelta(days=3) if j == 0 else None, name, 5, 6, 7, 8])
    book.save(folder / "tx.xlsx")
    measure("transaction-info", lambda: tx._read_workbook_groups(folder / "tx.xlsx"))

    benefit = p0.power_benefit
    field = next(iter(benefit.FIELDS))
    series = {start + timedelta(days=i): {field: tuple(map(float, range(24)))} for i in range(31)}
    cells = tuple(benefit.CellTarget("1月", f"C{i * 24 + h + 3}", day, h, field, "0.00", 1)
                  for i, day in enumerate(series) for h in range(24))
    plan = benefit.WorkbookPlan(path=folder / "sample.xlsx", station="归湖", cells=cells, fingerprint=(0, 0))
    measure("power-benefit", lambda: benefit.planned_workbook_changes(plan, series))

    trade = folder / "出清情况_2026-10-07.xlsx"
    p1._build_trading_workbook(trade)
    measure("trade-analysis", lambda: p1.trade_report.ReportBuilder(trade, folder / "sample.html").build())
    nodes = folder / "nodes.xlsx"
    book = Workbook()
    book.active.title = "2026-12-21"
    book.active.append(["节点名称", "数据项", *[f"{i//4:02}:{i%4*15:02}" for i in range(96)]])
    for i in range(1000):
        book.active.append([f"站点{i}500kV_1母", "节点电价", *range(96)])
    book.save(nodes)
    measure("section-analysis", lambda: p0.dedup.process_workbook(nodes, export_workbook=False))
    image = Image.new("RGB", (1400, 1100), "white")
    measure("daily-pdf-parser", lambda: p0.pdf_parser._score_quote_chart_candidate(image))
    comparison = folder / "出清情况（分公司2026.10.06）.xlsx"
    p1._build_comparison_workbook(comparison, date(2026, 10, 6))
    measure("market-report", lambda: p1.clearing.parse_day_ahead_comparison_workbook(comparison))
    report = load_module("probe_daily", ROOT / "modules/reports/daily_report/scripts/generate_red_marked_report.py")
    measure("report", lambda: report._ClearingWorkbookSnapshot(source)["2026年市场情况"].cell(7, 6).value)
    summary = folder / "日前交易结果查询.xlsx"
    p1._build_511_workbook(summary)
    measure("summary-upload", lambda: p1.sum511.parse_workbook(summary))

    group = load_module("probe_group", ROOT / "modules/upload/group_upload/upload_daily_report.py")
    files = [group.UploadFile(kind=k, path=folder / (k + "20260101.xlsx"), date="2026-01-01")
             for k in ("省内", "能销")]
    book = Workbook()
    book.active.title = "省内数据"
    book.active["C2"] = "=100-5-10"
    book.save(files[0].path)

    def province():
        out = group.update_province_excel_for_upload(None, "2026-01-02", files)
        out[0].path.unlink()

    with (patch.object(group, "fetch_startup_max", return_value=11),
          patch.object(group, "fetch_capacity_average", return_value=8), patch.object(group, "log")):
        measure("group-upload", province)
    record("private-batch-upload", private_batch(folder, repeats))
    wps = load_module("probe_wps", ROOT / "modules/upload/wps_writer/wps_operations.py")
    regions = [("2026年市场情况", f"B{i}:Y{i+23}") for i in range(4, 292, 24)]
    measure("wps-writer", lambda: wps.read_excel_ranges(source, regions))
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--baseline-dir", type=Path,
                        help="include previous generate_red_marked_report.py and toolbox-price-xlsx.exe")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("positive --repeats required")
    with (TemporaryDirectory(prefix="toolbox-stages-") as tmp,
          patch.dict(os.environ, TOOLBOX_DATA_ROOT=tmp, TOOLBOX_DOMAIN_BACKEND="auto",
                     TOOLBOX_XLSX_BACKEND="auto", TOOLBOX_500KV_BACKEND="auto")):
        with excel_session(cache=False):
            results = run(Path(tmp), args.repeats)
        if args.baseline_dir:
            results["report"]["comparison"] = compare_report(
                Path(tmp) / "market.xlsx", args.baseline_dir, args.repeats)
    args.output.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
