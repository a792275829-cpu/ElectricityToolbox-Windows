"""Compare an explicit pre-change forecast package and EXE against this checkout.

Capture before editing with --snapshot DIR, then --baseline-dir DIR --output FILE.
Uses generated data only. Each variant runs with its own native session.
"""
from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import hashlib
import importlib
import io
import json
import os
from pathlib import Path
import shutil
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

import numpy as np
from openpyxl import load_workbook
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
PROJECT = ROOT / "modules/analysis/guangdong_price"
EXE = "toolbox-price-xlsx.exe"
sys.path.insert(0, str(ROOT))
from shared.common import calendar as toolbox_calendar
from shared.native.excel import excel_session, native_binary
from shared.native.domain import invoke


def snapshot(directory):
    directory.mkdir(parents=True, exist_ok=False)
    shutil.copytree(PROJECT / "gd_price_forecast", directory / "gd_price_forecast",
                    ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy2(PROJECT / "train_d1_forecast.py", directory)
    shutil.copy2(ROOT / "modules/collectors/online_energy/export_online_energy.py", directory)
    shutil.copy2(ROOT / "modules/collectors/wind_forecast/wind_forecast_screenshot.py", directory)
    shutil.copy2(ROOT / "modules/reports/daily_pdf_parser/gd_pdf_tool/parser.py", directory)
    shutil.copy2(ROOT / "modules/reports/daily_report/scripts/generate_red_marked_report.py", directory)
    shutil.copy2(native_binary(), directory / EXE)


def load_variant(directory):
    for key in list(sys.modules):
        if key in {"train_d1_forecast", "gd_price_forecast"} or key.startswith("gd_price_forecast."):
            del sys.modules[key]
    sys.path.insert(0, str(directory))
    try:
        app = importlib.import_module("train_d1_forecast")
        data = importlib.import_module("gd_price_forecast.data")
        calendar = importlib.import_module("gd_price_forecast.calendar_features")
        return app, data, calendar
    finally:
        sys.path.pop(0)


def make_frame(columns):
    times = pd.date_range("2025-01-01", periods=365 * 96, freq="15min")
    index = np.arange(len(times))
    frame = pd.DataFrame({"日期": times.normalize(), "时刻": times.strftime("%H:%M"),
                          "全省日前平均电价": 320 + np.sin(index / 16.) * 20 + index % 17})
    for i, column in enumerate(columns):
        frame[column] = 10000. + i * 100 + index % 199
    return frame


def workbook_values(path, days=15):
    book = load_workbook(path, read_only=True, data_only=False)
    try:
        result = []
        for i, sheet in enumerate(book, 1):
            cells = [[(cell.value, cell.number_format) for cell in row] for row in sheet]
            if (sheet.title != f"D+{i}日前电价" or len(cells) != 97
                    or [c[0] for c in cells[0]] != ["日期", "时刻", "日前电价"]
                    or any(row[2][1] != "0.00" or not np.isfinite(row[2][0]) for row in cells[1:])):
                raise AssertionError("forecast sheet contract")
            result.append((sheet.title, cells))
        if len(result) != days:
            raise AssertionError("unexpected sheet count")
        return result
    finally:
        book.close()


def verify(expected, actual):
    if isinstance(expected, pd.DataFrame):
        pd.testing.assert_frame_equal(expected, actual, check_exact=True)
    elif isinstance(expected, np.ndarray):
        np.testing.assert_array_equal(expected, actual)
    elif isinstance(expected, pd.Series):
        pd.testing.assert_series_equal(expected, actual, check_exact=True)
    elif isinstance(expected, (list, tuple)):
        if len(expected) != len(actual):
            raise AssertionError("mismatched length")
        for left, right in zip(expected, actual):
            verify(left, right)
    elif expected != actual:
        raise AssertionError("different result")


def run(args, folder):
    from gd_price_forecast.features import FORECAST_COLUMNS
    frame = make_frame(FORECAST_COLUMNS)
    options_pipeline = {"use_future_inputs": False}
    if args.published:
        snap = frame.iloc[-96:].copy()
        snap["日期"] = pd.Timestamp("2026-01-01")
        receipt = dict(target_date="2026-01-01", cutoff="2025-12-31T23:00:00+08:00",
                       publications=[dict(field=c, published_at="2025-12-31T20:00:00+08:00")
                                     for c in FORECAST_COLUMNS])
        options_pipeline = dict(use_future_inputs=True, future_snapshot=snap, snapshot_receipt=receipt)
    inputs = folder / "synthetic.xlsx"
    if args.pipeline:
        frame.to_excel(inputs, sheet_name="整合数据", index=False, engine="openpyxl")
        digest = hashlib.sha256(inputs.read_bytes()).digest()
    variants = {"before": (args.baseline_dir, args.baseline_dir / EXE),
                "after": (PROJECT, native_binary())}
    timings, references = {}, {}
    for iteration in range(args.repeats + 1):
        for key in (("before", "after") if iteration % 2 == 0 else ("after", "before")):
            directory, binary = variants[key]
            app, data, calendar = load_variant(directory)
            output = folder / key
            with (patch.dict(os.environ, TOOLBOX_NATIVE_BINARY=str(binary),
                             TOOLBOX_DOMAIN_BACKEND="rust", TOOLBOX_XLSX_BACKEND="rust",
                             TOOLBOX_FEATURE_BACKEND="auto", TOOLBOX_EXCEL_SESSION="session"),
                  patch.object(calendar, "load_calendars", return_value=toolbox_calendar.BUILTIN_CALENDARS),
                  excel_session()):
                invoke("forecast", "baseline", {"values": [1.], "shift": 0})

                def measure(stage, func, readback=lambda x: x):
                    start = perf_counter()
                    value = func()
                    elapsed = (perf_counter() - start) * 1000
                    result = readback(value)
                    if stage in references:
                        verify(references[stage], result)
                    else:
                        references[stage] = result
                    if iteration:
                        timings.setdefault(stage, {}).setdefault(key, []).append(elapsed)

                def prepare():
                    normalized = app.load_model_data("in-memory.xlsx")
                    import inspect
                    kwargs = ({"_normalized": normalized}
                              if "_normalized" in inspect.signature(app.split_labeled_prediction_dates).parameters else {})
                    return app.split_labeled_prediction_dates(normalized, **kwargs)

                with patch.object(data, "read_model_frame", return_value=frame):
                    measure("prepare_365d", prepare)
                measure("folds_365d", lambda: app.make_date_splits(frame))
                measure("published_365d", lambda: app.build_features(
                    frame, exogenous_mode="published", holidays=True, supply=True))
                forecast = app.append_prediction_days(frame, 15)
                options = dict(exogenous_mode="lagged")
                matrix, _, identity = app.build_features(forecast, **options)

                def predict(_, x):
                    return (x["price_lag_1d"] * .6 + x["price_same_slot_mean_14d"] * .4).to_numpy()

                with patch.object(app, "predict_model", side_effect=predict):
                    measure("recursive_15d", lambda: app._recursive_prediction(
                        forecast, None, .25, feature_options=options, prepared_features=(matrix, identity)))
                if args.pipeline:
                    # Time real production calls without replacing the estimator.
                    totals = {}
                    captured = {}

                    def timed(label, function):
                        def wrapper(*a, **kw):
                            start = perf_counter()
                            value = function(*a, **kw)
                            totals[label] = totals.get(label, 0.) + (perf_counter() - start) * 1000
                            if label == "read_xlsx":
                                captured["source"] = value
                            elif label == "write_xlsx":
                                captured["predictions"] = a[1]
                            return value
                        return wrapper

                    with (patch.object(app, "fit_model", timed("fit_models", app.fit_model)),
                          patch.object(data, "read_model_frame", timed("read_xlsx", data.read_model_frame)),
                          patch.object(app, "write_price_workbook", timed("write_xlsx", app.write_price_workbook)),
                          redirect_stdout(io.StringIO())):
                        measure(f"pipeline_365d_{args.days}d", lambda: app.run_pipeline(
                            inputs, output, forecast_days=args.days, **options_pipeline),
                            lambda metrics: (metrics, captured["source"], captured["predictions"],
                                             workbook_values(next(output.glob("*.xlsx")), args.days)))
                    if iteration:
                        for label, ms in totals.items():
                            timings.setdefault(label, {}).setdefault(key, []).append(ms)
                    if hashlib.sha256(inputs.read_bytes()).digest() != digest:
                        raise AssertionError("source workbook changed")
            print(f"{iteration}/{args.repeats} {key} verified", flush=True)
    for stage in timings.values():
        stage["before_ms"] = median(stage["before"])
        stage["after_ms"] = median(stage["after"])
        stage["speedup"] = stage["before_ms"] / stage["after_ms"]
        stage["saved_ms"] = stage["before_ms"] - stage["after_ms"]
    return dict(repeats=args.repeats, unit="ms", warmup=1, order="alternating",
                parity="exact", rows=len(frame), stages=timings,
                days=args.days, published=args.published,
                checks=["source_frame", "prediction_frame", "metrics", "xlsx_values_and_formats",
                        "source_digest"] if args.pipeline else [],
                mae=references[f"pipeline_365d_{args.days}d"][0]["mae"] if args.pipeline else None,
                model=app.MODEL_CONFIG if args.pipeline else None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--baseline-dir", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--pipeline", action="store_true")
    parser.add_argument("--days", type=int, choices=(1, 15), default=15)
    parser.add_argument("--published", action="store_true")
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if args.snapshot:
        snapshot(args.snapshot)
    else:
        if not args.baseline_dir or not args.output or args.repeats < 1:
            parser.error("supply --baseline-dir, --output and positive --repeats")
        sys.path.insert(0, str(PROJECT))
        with TemporaryDirectory(prefix="forecast-bench-") as tmp, patch.dict(
                os.environ, TOOLBOX_DATA_ROOT=tmp, OMP_NUM_THREADS="2"):
            result = run(args, Path(tmp))
        args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        for key, row in result["stages"].items():
            print(key, round(row["before_ms"], 2), round(row["after_ms"], 2),
                  round(row["speedup"], 2))
