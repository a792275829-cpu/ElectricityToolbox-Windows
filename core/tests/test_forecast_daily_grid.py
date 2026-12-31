"""Daily transport must keep pandas frame semantics and fail closed on bad input."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

TOOLBOX_TEST_TAGS = ()
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "modules/analysis/guangdong_price"))

from gd_price_forecast import data, evaluation, features
from gd_price_forecast import calendar_features as calendar
from shared.common.calendar import _parse_year
from shared.native.excel import excel_session


def sample(days=4):
    time = pd.date_range("2024-02-27", periods=days * 96, freq="15min")
    return pd.DataFrame({"日期": time.normalize(), "时刻": time.strftime("%H:%M"),
                         data.TARGET: np.arange(len(time), dtype=float), "实际出力": 10.})


class DailyGridTests(unittest.TestCase):
    def test_model_reader_date_epochs_and_exceptional_cells(self):
        from openpyxl import Workbook
        from openpyxl.utils.datetime import CALENDAR_MAC_1904, CALENDAR_WINDOWS_1900
        from shared.native.excel import call, native_binary, read_model_frame
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.xlsx"
            for epoch in (CALENDAR_MAC_1904, CALENDAR_WINDOWS_1900):
                book = Workbook()
                book.epoch = epoch
                sheet = book.create_sheet("整合数据")
                frame = sample()
                sheet.append(list(frame.columns))
                for row in frame.itertuples(index=False, name=None):
                    sheet.append(row)
                sheet["C4"] = None
                sheet["C7"] = 312.1234567890543
                for exceptional in (False, True):
                    if exceptional:
                        sheet["C3"] = 2 ** 54
                        sheet["D3"] = "#N/A"
                    book.save(path)
                    raw = call(native_binary(), "read_frame", path, selected=["整合数据"],
                               payload={"model": True})["sheets"][0]
                    self.assertEqual("model_date_column" in raw, not exceptional)
                    with patch.dict(os.environ, TOOLBOX_XLSX_BACKEND="rust"):
                        actual = read_model_frame(path)
                    pd.testing.assert_frame_equal(actual, pd.read_excel(path, sheet_name="整合数据"),
                                                  check_exact=True)
                book.close()

    def test_incremental_all_features_and_fallback(self):
        frame = sample(25)
        frame[features.FORECAST_COLUMNS[0]] = np.arange(len(frame)) % 41
        frame.loc[111, data.TARGET] = np.nan
        frame.iloc[-3 * 96:, 2] = np.nan
        dates = frame["日期"].unique()[-3:]
        options = dict(exogenous_mode="lagged", holidays=True)
        with patch.object(calendar, "load_calendars", return_value={}):
            matrix, _, keys = features.build_features(frame, **options)
            prepared = matrix, keys
            self.assertIsNotNone(features.incremental_base(frame, dates, options, prepared))
            for step in (1, 2):
                start = len(frame) - (3 - step) * 96
                frame.iloc[start-96:start, 2] = 330.1 + np.sin(np.arange(96))
                full, _, _ = features.build_features(frame, **options)
                updated, identity = features.incremental_day(frame, prepared, start)
                pd.testing.assert_frame_equal(full.iloc[start:start+96], updated, check_exact=True)
                pd.testing.assert_frame_equal(keys.iloc[start:start+96], identity)
            with patch.object(data, "_invoke_forecast", return_value=None):
                self.assertIsNone(features.incremental_day(frame, prepared, start))
            missing = frame.drop(index=range(96, 192)).reset_index(drop=True)
            self.assertIsNone(features.incremental_base(missing, dates, options,
                              (matrix.iloc[:len(missing)], missing[["日期", "时刻"]])))
            self.assertIsNone(features.incremental_base(frame, dates, {"exogenous_mode":"legacy"}, prepared))

    def setUp(self):
        self.enterContext(patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="rust",
                                     TOOLBOX_FEATURE_BACKEND="auto"))
        self.enterContext(excel_session())

    def load(self, frame):
        with patch.object(data, "read_model_frame", return_value=frame):
            return data.load_model_data("synthetic.xlsx")

    def test_regular_grid_leap_day_and_label_order(self):
        frame = sample()
        frame.index += 37
        frame["时刻"] += ":00"
        frame.iloc[96:192, 2] = np.nan
        frame.iloc[-96:, 2] = np.nan
        original = frame.copy()
        with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="python"):
            expected = self.load(frame)
            split = data.split_labeled_prediction_dates(expected)
        with patch.object(data, "_normalize", side_effect=AssertionError("duplicate parsing")):
            actual = self.load(frame)
            pd.testing.assert_frame_equal(actual, expected, check_exact=True)
            for a, b in zip(data.split_labeled_prediction_dates(actual, actual), split):
                pd.testing.assert_frame_equal(a, b, check_exact=True)
        pd.testing.assert_frame_equal(original, frame)

    def test_irregular_rows_are_never_inferred_from_first_day(self):
        frame = sample()
        shuffled = frame.sample(frac=1, random_state=7)
        pd.testing.assert_frame_equal(self.load(shuffled), self.load(frame))
        for slot in ("00:00", "00:07", "not-a-time"):
            invalid = frame.copy()
            invalid.loc[97, "时刻"] = slot
            with self.subTest(slot=slot), self.assertRaises(ValueError):
                self.load(invalid)
        for invalid in (frame.drop(index=range(96, 192)), frame.iloc[1:]):
            with self.assertRaises(ValueError):
                self.load(invalid)
        frame.loc[98, data.TARGET] = np.nan
        with self.assertRaisesRegex(ValueError, "部分缺失"):
            data.split_labeled_prediction_dates(frame, frame)

    def test_auto_supports_older_binary_and_python_skips_grid(self):
        frame = sample()
        with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="auto"), patch.object(
                data, "_invoke_forecast", return_value=None):
            auto = self.load(frame)
            result = data.split_labeled_prediction_dates(auto, auto)
        with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="python"):
            pd.testing.assert_frame_equal(auto, self.load(frame))
            pd.testing.assert_frame_equal(result[0], auto)
            self.assertTrue(result[1].empty)

    def test_folds_preserve_unordered_and_partial_day_row_indices(self):
        frame = sample(45).drop(index=[3, 201, 305]).sample(frac=1, random_state=10)
        for holdout in (0, 7, 14):
            folds, held = evaluation.make_date_splits(frame, holdout)
            expected, test = evaluation._make_date_splits_python(frame, holdout)
            np.testing.assert_array_equal(held, test)
            self.assertEqual(len(folds), len(expected))
            for pair, oracle in zip(folds, expected):
                for a, b in zip(pair, oracle):
                    np.testing.assert_array_equal(a, b)

    def test_replaced_calendar_unknown_year_and_adjusted_weekend(self):
        frame = sample(22)
        frame["日期"] += pd.Timestamp("2027-12-27") - frame["日期"].min()
        config = {2028: _parse_year(2028, [(1, "2027-12-31", "2028-01-03")], ["2028-01-08"])}
        with patch.object(calendar, "load_calendars", return_value=config):
            actual, _, _ = features.build_features(frame, holidays=True, exogenous_mode="none")
            expected = calendar.calendar_features(frame["日期"])
        pd.testing.assert_frame_equal(actual[expected.columns], expected, check_exact=True)
