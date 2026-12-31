"""Local multi-day update probes. Every trial commits only to a temporary copy."""
import argparse
from collections import defaultdict
from contextlib import ExitStack
from datetime import date, timedelta
import json
import os
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / p) for p in ("", "core", "core/tests")]
from toolbox.runtime import load_module
from shared.native.excel import excel_session
from shared.native import workbook as native
from test_transaction_info_update import TransactionInfoUpdateTests as Tx

START = date(2026, 1, 1)


def sample(folder, kind, app):
    path = folder / (kind + ".xlsx")
    book = Workbook()
    if kind == "transaction":
        sheet = book.active
        sheet.title = app.SHEET_NAME
        for i in range(180):
            day = START + timedelta(days=i)
            for j, name in enumerate(app.CATEGORY_ORDER):
                sheet.append([None, None, day if not j else None, name,
                              *([None] * 4 if name == "西电" else [1, 2, 3, 4]), None,
                              day - timedelta(days=3) if not j else None, name, 5, 6, 7, 8])
            sheet.append([None])
        sheet["E1"] = "=1+2"
    else:
        if kind == "market":
            titles, width = ("2026年市场情况", "2026年运行方式及成本"), 69
        else:
            titles, width = (app.DAY_AHEAD_SHEET, app.REAL_TIME_SHEET), 24
        for index, title in enumerate(titles):
            sheet = book.active if not index else book.create_sheet()
            sheet.title = title
            sheet.append(["日期", *map(str, range(width))])
            for i in range(365):
                sheet.append([START + timedelta(days=i), *range(width)])
            sheet["B2"] = "=1+2"
            if kind == "market":
                sheet["D360"] = "=2+3"
    book.save(path)
    book.close()
    return path.read_bytes()


def trial(folder, kind, app, count, source):
    path = folder / (kind + ".xlsx")
    path.write_bytes(source)
    totals = defaultdict(float)
    days = [START + timedelta(days=i) for i in range(365-count, 365)]
    if kind == "spot":
        target = app.TargetSpec("归湖", path, ("tenant",), ("unit",))
        values = {d: tuple(120. + h for h in range(24)) for d in days}
        prices = app.TargetPrices(target=target, tenant_name="tenant", unit_id="u1",
                                  unit_name="unit", day_ahead=values, real_time=values)
    if kind == "transaction":
        days = [START + timedelta(days=i) for i in range(180-count, 180)]
        pairs = [app.build_daily_load_pair(d, Tx._payload(d), Tx._payload(d-timedelta(days=3))) for d in days]
    with ExitStack() as stack:
        def watch(obj, name, label):
            original = getattr(obj, name)
            def timed(*args, **kwargs):
                t = perf_counter()
                result = original(*args, **kwargs)
                totals[label] += (perf_counter()-t)*1000
                return result
            stack.enter_context(patch.object(obj, name, timed))
        watch(app, "commit_workbooks", "commit_including_readback")
        if kind == "market":
            watch(app, "load_workbook_checked", "scan")
            watch(app, "save_market_workbook", "patch")
            watch(native, "read_snapshots", "readback")
        else:
            watch(app, "verify_workbook", "readback")
            if kind == "transaction":
                watch(app, "_read_workbook_groups", "scan")
                watch(app, "_write_patched_workbook", "patch")
            else:
                watch(native, "scan_spot", "scan")
                watch(app, "patch_xlsx_values", "patch")
        t = perf_counter()
        if kind == "market":
            with app.workbook_write_session(path, create_backup=True) as session:
                for d in days:
                    app.write_market_row_values(path, d, list(range(100, 120)), start_column="B",
                                                expected_count=20, label="日前", overwrite=True)
                    session.commit()
        elif kind == "transaction":
            pending = app.prepare_workbook(path, pairs, overwrite=True)
            app.commit_prepared_workbook(pending, create_backup=True)
        else:
            pending = app.prepare_workbook(prices, overwrite=True)
            app.commit_prepared_workbooks((pending,), create_backup=True)
        totals["total"] = (perf_counter()-t)*1000
    backups = list(folder.glob("*.备份*"))
    if len(backups) != 1 or backups[0].read_bytes() != source:
        raise AssertionError("backup verification")
    book = load_workbook(path, data_only=False)
    try:
        sheet = book.active
        if sheet["E1" if kind == "transaction" else "B2"].value != "=1+2":
            raise AssertionError("formula changed")
        if kind == "market" and sheet["D360"].value != "=2+3":
            raise AssertionError("formula overwritten")
        for day in days:
            n = (day - START).days
            cell = sheet.cell(n * 7 + 1, 5) if kind == "transaction" else sheet.cell(n+2, 2)
            if cell.value != dict(market=100, transaction=1000, spot=120)[kind]:
                raise AssertionError("date/price mismatch")
    finally:
        book.close()
    return totals


def run(folder, repeats):
    result = {}
    for name, script in (("spot", "modules/collectors/spot_price/update_spot_prices.py"),
                         ("transaction", "modules/collectors/transaction_info/update_transaction_info.py"),
                         ("market", "modules/collectors/market_table/update_market_table.py")):
        app = load_module("bench_" + name, ROOT / script)
        source = sample(folder, name, app)
        for count in (3, 7):
            samples = []
            for i in range(repeats + 1):
                with TemporaryDirectory(dir=folder) as tmp:
                    timings = trial(Path(tmp), name, app, count, source)
                if i:
                    samples.append(timings)
            medians = {k: median(row[k] for row in samples) for k in samples[0]}
            result[f"{name}_{count}"] = dict(samples=samples, median_ms=medians)
            print(name, count, medians, flush=True)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    with TemporaryDirectory() as tmp, patch.dict(os.environ, TOOLBOX_DATA_ROOT=tmp,
            TOOLBOX_DOMAIN_BACKEND="rust", TOOLBOX_XLSX_BACKEND="rust"), excel_session(cache=False):
        result = run(Path(tmp), args.repeats)
    args.output.write_text(json.dumps(result, indent=2), encoding="utf-8")
