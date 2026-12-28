import os
import random
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import openpyxl

import export_online_energy as energy
import fetch_daily_data as daily
import fetch_load_compare as load
import fetch_price_board as board
from toolbox_native_excel import excel_session

TOOLBOX_TEST_TAGS = ()
DAY = "2024-02-29"


class NativeReportTests(unittest.TestCase):
    def parity(self, fn, *args, **kwargs):
        with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="python"):
            expected = fn(*args, **kwargs)
        with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="rust"):
            actual = fn(*args, **kwargs)
        self.assertEqual(actual, expected)
        return actual

    def test_load_versions_dates_ties_and_blank_totals(self):
        periods = [
            None, {"date": "2024-02-30", "loadVal": [500]},
            {"date": "2024-03-01", "sum": 3, "loadVal": [10, -5]},
            {"date": DAY, "versionDate": "a", "loadVal": [60]},
            {"date": DAY + " 00:00", "versionDate": "b", "sum": "0",
             "loadVal": [False, "NaN", float("inf"), None, "10", -5]},
            {"date": DAY, "versionDate": "b", "loadVal": [50]},
        ]
        series = {"forecastPeriodList": periods}
        with excel_session(), patch.object(load, "log"):
            for point in (24, 96):
                result = self.parity(load.build_summary, series, DAY, "2024-03-01", point=point)
                self.assertEqual(result["maxTime"], "2024/02/29 " + ("04:00" if point == 24 else "01:00"))
                self.assertEqual(result["totalEnergy"], 3)
                self.assertEqual(result["missingPointCount"], point * 2 - 4)
                result = self.parity(load.build_summary, series, "2024-02-28", "2024-03-01", point=point)
                self.assertIsNone(result["totalEnergy"])

    def test_load_errors_are_business_errors_in_both_modes(self):
        for values in ([], [True, None], [1] * 25):
            series = {"forecastPeriodList": [{"date": DAY, "loadVal": values}] if values else []}
            errors = []
            for mode in ("python", "rust"):
                with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND=mode), self.assertRaises(RuntimeError) as error:
                    load.build_summary(series, DAY, DAY, point=24)
                errors.append(str(error.exception))
            self.assertEqual(errors[0], errors[1])

    def test_split_load_types_and_independent_versions(self):
        old = {"date": DAY, "versionDate": "a", "max": 0, "sum": "1.23"}
        new = dict(old, versionDate="b", max=3, min="bad")
        rows = [{"loadType": 2, "forecastPeriodList": [old]},
                {"loadType": "10", "actualPeriodList": [dict(old, date="2024-02-28")]},
                {"loadType": 2, "forecastPeriodList": [new], "actualPeriodList": [old]}]
        with patch.object(daily, "request_json_with_retry", return_value={"data": {"dataNetLoadDTOList": rows}}):
            result = self.parity(daily.fetch_load_info_summary, None, date_text=DAY, province_area_id="044")
        self.assertEqual(list(result["byType"]), ["2", "10"])

    def test_forecast_and_price_rounding(self):
        rng = random.Random(17)
        with excel_session(), patch.object(daily, "log"):
            for size in (0, 4, 95, 96, 97, 96, 96):
                points = [rng.uniform(-1e3, 1e3) for _ in range(size)]
                self.parity(daily.build_forecast_row, {"date": DAY, "forecastPower": points})
                self.parity(board.build_price_summary, DAY, "日前", "PRE", {"data": {
                    "avgList": points, "minList": [None, "bad", "-1.03125"], "maxList": [0, "3.09375"]}})
            result = self.parity(daily.build_forecast_row, {
                "forecastPower": [1] * 96, "modifyForecastPower": [0, False, "bad", None] + [0] * 92})
            self.assertEqual(result["hours"], [None] + [0] * 23)

    def test_price_workbook_readback(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="rust"):
            selected = [board.build_price_summary(DAY, "日前", "PRE", {"data": {"avgList": [0, 1.5]}}),
                        board.build_price_summary(DAY, "实时", "RT", {})]
            payload = board.build_output_payload(DAY, None, selected, [])
            path = board.save_output(payload, Path(folder))
            workbook = openpyxl.load_workbook(path, data_only=True)
            try:
                sheet = workbook["汇总"]
                self.assertEqual([cell.value for cell in sheet["A5:H5"][0]],
                                 ["日前", DAY, 0.75, 2, None, None, None, None])
                self.assertEqual([cell.value for cell in sheet["A6:D6"][0]], ["实时", DAY, None, 0])
                self.assertEqual(sheet["C5"].number_format, "General")
            finally:
                workbook.close()

    def test_sparse_blocks_order_and_plan_date_conflicts(self):
        rows = [
            dict(company="清远电厂", unit="#3,#4", time="00:00", onlineEle=None, planDate=DAY, planEle=0),
            dict(company="清远电厂", unit="#1", time="01:00", onlineEle=12, planDate=DAY, planEle=3),
            dict(company="海门电厂", unit="#1", time="01:00", onlineEle=0),
        ]
        blocks = self.parity(energy.build_company_blocks, rows)
        self.assertEqual(blocks[-1]["rows"][0], [None, 0, 0, None])
        rows[1]["planDate"] = "2024-03-01"
        for mode in ("python", "rust"):
            with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND=mode), self.assertRaisesRegex(ValueError, "日期不一致"):
                energy.build_company_blocks(rows)

    def test_missing_binary_falls_back_only_in_auto(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(
            os.environ, TOOLBOX_NATIVE_BINARY=str(Path(folder) / "missing.exe"), TOOLBOX_DOMAIN_BACKEND="auto"
        ):
            self.assertEqual(daily.build_forecast_row({"forecastPower": [1] * 96})["dailyTotal"], 24)
            with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="rust"), self.assertRaises(RuntimeError):
                daily.build_forecast_row({"forecastPower": [1] * 96})

    def test_older_backend_rejecting_action(self):
        with patch("toolbox_native_domain.call", side_effect=ValueError("unknown action")):
            with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="auto"), self.assertWarns(RuntimeWarning):
                result = board.build_price_summary(DAY, "日前", "PRE", {"data": {"avgList": [0, 1]}})
                self.assertEqual(result["dailyAvgPrice"], 0.5)
            with patch.dict(os.environ, TOOLBOX_DOMAIN_BACKEND="rust"), self.assertRaisesRegex(ValueError, "unknown"):
                board.build_price_summary(DAY, "日前", "PRE", {})
