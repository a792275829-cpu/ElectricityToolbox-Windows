from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import openpyxl
from docx import Document

import fetch_daily_data as daily
import fetch_load_compare as load
import generate_red_marked_report as report

TOOLBOX_TEST_TAGS = ()

DAY = "2026-11-12"
NEXT = "2026-11-13"


class ReportCurveTests(unittest.TestCase):
    def test_latest_version_per_requested_day(self):
        periods = [
            {"date": NEXT, "versionDate": "2026-11-12", "loadVal": [30] * 96, "sum": 3},
            {"date": DAY, "versionDate": "2026-11-11", "loadVal": [20] * 96, "sum": 2},
            {"date": DAY + " 00:00:00", "versionDate": "2026-11-10", "loadVal": [10] * 96, "sum": 1},
        ]
        series = {"forecastPeriodList": periods}
        one = load.build_summary(series, DAY, DAY, point=96)
        self.assertEqual((one["dayCount"], one["pointCount"], one["avgValue"], one["totalEnergy"]), (1, 96, 20, 2))
        both = load.build_summary(series, DAY, NEXT, point=96)
        self.assertEqual((both["dayCount"], both["pointCount"], both["avgValue"], both["totalEnergy"]), (2, 192, 25, 5))
        with self.assertRaises(RuntimeError):
            load.build_summary(series, "2026-11-10", "2026-11-10", point=96)

    def test_day_ahead_and_actual_are_filtered_independently(self):
        other = {"date": NEXT, "max": 999}
        old = {"date": DAY, "versionDate": DAY + " 01:00:00", "max": 10}
        new = {"date": DAY, "versionDate": DAY + " 02:00:00", "max": 20}
        rows = [{"loadType": 1, "forecastPeriodList": [other, old, new],
                 "actualPeriodList": [old, other]},
                {"loadType": 1, "actualPeriodList": [dict(new, max=30)]},
                {"loadType": 2, "actualPeriodList": [other]}]
        with patch.object(daily, "request_json_with_retry", return_value={"data": {"dataNetLoadDTOList": rows}}):
            result = daily.fetch_load_info_summary(None, date_text=DAY, province_area_id="044")["byType"]
        self.assertEqual(result["1"]["dayAhead"]["max"], 20)
        self.assertEqual(result["1"]["actual"]["max"], 30)
        self.assertIsNone(result["2"]["actual"]["max"])

    def test_invalid_points_keep_time_and_missing_energy_stays_blank(self):
        values = [None, "", "bad", "NaN", float("inf"), False] + [20] * 90
        period = {"date": DAY, "loadVal": values}
        series = {"forecastPeriodList": [period]}
        selected = load.build_summary(series, DAY, DAY, point=96)
        self.assertEqual((selected["missingPointCount"], selected["minValue"], selected["avgValue"]), (6, 20, 20))
        self.assertEqual(selected["minTime"], "2026/11/12 01:30")
        period.update(loadVal=[0] * 96, sum=0)
        compare = load.build_summary(series, DAY, DAY, point=96)
        payload = load.build_output_payload([load.build_subject_payload("统调负荷", "1", selected, compare)])
        with tempfile.TemporaryDirectory() as directory:
            path = load.save_output(payload, Path(directory))
            wb = openpyxl.load_workbook(path, data_only=True)
            try:
                self.assertEqual([c.value for c in wb["对比汇总"]["C13:F13"][0]], [None, 0, None, None])
                self.assertEqual([c.value for c in wb["统调负荷"]["B10:E10"][0]], [20, 0, 20, None])
                self.assertEqual(wb["统调负荷"]["C10"].number_format, "General")
            finally:
                wb.close()

    def test_forecast_round_trip(self):
        """残缺日不能把部分合计或模板旧值写入日报，真实零值仍显示。"""
        curves = [[40] * 95, [40] * 96, [40] * 97, [None] + [40] * 95, [0] * 96]
        rows = [daily.build_forecast_row({"date": DAY, "forecastPower": values}) for values in curves]
        self.assertEqual([row["dailyTotal"] for row in rows], [None, 960, None, None, 0])
        self.assertEqual([row["dailyAverage"] for row in rows], [None, 40, None, None, 0])
        for values in ([40] * 96 + [None], [40] * 95 + ["NaN"]):
            self.assertIsNone(daily.build_forecast_row({"modifyForecastPower": values})["dailyTotal"])
        forecast = dict(rows=rows, orgName="测试", unitName="测试", selectedDate=DAY,
                        forecastStartDate=DAY, forecastEndDate=NEXT)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "forecast.xlsx"
            wb = openpyxl.Workbook()
            daily.write_rolling_forecast_sheet(wb, forecast)
            wb.save(path)
            wb.close()
            wb = openpyxl.load_workbook(path, data_only=True)
            try:
                sheet = wb["多日滚动预测"]
                self.assertEqual([c.value for c in sheet["B10:E10"][0]], [None, None, None, 40])
                self.assertEqual([c.value for c in sheet["A11:D11"][0]], [DAY, 0, 0, 0])
                self.assertEqual(sheet["B11"].number_format, "General")
            finally:
                wb.close()
            rows[0]["dailyTotal"] = 950  # 旧采集结果中的部分合计
            doc = Document()
            table = doc.add_table(rows=26, cols=6)
            table.cell(1, 4).text = "旧值"
            report.fill_forecast_table(table, forecast)
            path = path.with_suffix(".docx")
            doc.save(path)
            table = Document(path).tables[0]
            self.assertEqual([cell.text for cell in table.rows[1].cells[1:]], ["", "96", "", "", "0"])
            self.assertEqual((table.cell(2, 4).text, table.cell(3, 4).text), ("", "4"))
