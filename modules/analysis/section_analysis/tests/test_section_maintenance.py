import json
import os
import sys
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

from openpyxl import Workbook

MODULE_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = MODULE_ROOT.parents[2]
for _path in (str(MODULE_ROOT), str(REPO_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from shared.section.maintenance import (
    API_PATH,
    LINE_ENDPOINTS,
    attach_maintenance,
    fetch_snapshot,
    normalize_snapshot,
    workbook_trade_date,
)

DAY = date(2026, 11, 10)


def record(name="胪岗站胪盘乙线", kind="LINE", diff="EQUAL", voltage=500):
    return dict(
        elementName=name,
        deviceType=kind,
        diff=diff,
        voltageLevel=voltage,
        startDate="2026-10-03 00:00:00",
        endDate="2026-11-10 00:00:00",
        runDate="2026-11-10 00:00:00",
    )


def snapshot(records):
    return dict(run_date="2026-11-10", compare_date="2026-11-09", records=records)


class MaintenanceTests(unittest.TestCase):
    def workbook(self, directory, title, top=None):
        path = Path(directory) / "错误文件日期2026-01-01.xlsx"
        book = Workbook()
        sheet = book.active
        sheet.title = title
        if top:
            sheet.append([top])
        sheet.append(["节点名称", "数据项", "00:00", "00:15"])
        sheet.append(["胪岗站", "电价(元/MWh)", 100, 200])
        sheet.append(["盘龙站", "电价(元/MWh)", 200, 100])
        book.save(path)
        book.close()
        return path

    def test_date_uses_sheet_title_and_not_filename(self):
        with TemporaryDirectory() as d:
            self.assertEqual(workbook_trade_date(self.workbook(d, "日前节点电价查询(2026-11-10)")), DAY)

    def test_date_supports_title_cell_and_rejects_conflicts_or_missing(self):
        with TemporaryDirectory() as d:
            self.assertEqual(workbook_trade_date(self.workbook(d, "电价", "运行日：2026年11月10日")), DAY)
            for title, top in [("电价", None), ("电价2026-11-09", "2026-11-10")]:
                with self.assertRaises(ValueError):
                    workbook_trade_date(self.workbook(d, title, top))

    def test_snapshot_rejects_wrong_day_and_comparison_day(self):
        for key in ("run_date", "compare_date"):
            raw = snapshot([record()])
            raw[key] = "2026-11-08"
            with self.assertRaises(ValueError):
                normalize_snapshot(raw, DAY)

    def test_interface_capture_validates_http_business_status_and_dates(self):
        capture = dict(
            status=200,
            url="https://example.test" + API_PATH + "?runDate=2026-11-10&compareDate=2026-11-09",
            payload=dict(retCode="T200", data=[record()]),
        )
        self.assertEqual(normalize_snapshot(capture, DAY)["records"], [record()])
        for bad in (dict(capture, status=401), dict(capture, payload=dict(retCode="F500", data=[]))):
            with self.assertRaises(ValueError):
                normalize_snapshot(bad, DAY)

    def test_seven_line_records_map_to_six_edges_and_keep_equipment_separate(self):
        rows = [
            record(name)
            for name in (
                "广蓄A厂蓄荔甲线",
                "广蓄B厂蓄能AB联线",
                "胪岗站海胪丙线",
                "胪岗站胪盘乙线",
                "陆丰站陆吉甲线",
            )
        ]
        rows += [record(f"盘龙站500kV盘吉{c}线5043开关", "SWITCH") for c in "甲乙"]
        rows += [
            record("盘龙站500kV第五串联络5052开关", "SWITCH"),
            record("广蓄A厂500kV#1主变", "MAINCHANGE"),
            record(voltage=220),
        ]
        data = dict(edges=[dict(a=a, b=b) for a, b in LINE_ENDPOINTS.values()])
        attach_maintenance(data, snapshot(rows))
        self.assertEqual(data["maintenance"]["matched_records"], 7)
        self.assertEqual(data["maintenance"]["matched_edges"], 6)
        self.assertEqual(len(data["maintenance"]["separate"]), 2)
        self.assertEqual(data["maintenance"]["unmatched"], [])
        self.assertTrue(all("2026-10-03 起" in r["label"] for e in data["edges"] for r in e["maintenance"]))

    def test_api_integer_float_and_decimal_text_voltages_select_the_same_lines(self):
        for voltage in (500, 500.0, "500", "500.0", " 500.00 "):
            with self.subTest(voltage=voltage):
                data = dict(edges=[dict(a="胪岗站", b="盘龙站")])
                attach_maintenance(data, snapshot([record(voltage=voltage), record(voltage=220.0)]))
                self.assertEqual(data["maintenance"]["voltage_500"], 1)
                self.assertEqual(data["maintenance"]["matched_records"], 1)
                self.assertEqual(data["maintenance"]["matched_edges"], 1)
        for voltage in (220.0, "220.0", "500.1", None, "invalid", "NaN"):
            with self.subTest(voltage=voltage):
                data = dict(edges=[dict(a="胪岗站", b="盘龙站")])
                attach_maintenance(data, snapshot([record(voltage=voltage)]))
                self.assertEqual(data["maintenance"]["matched_edges"], 0)

    def test_removed_records_do_not_blacken_running_day(self):
        removed = record(diff="DELETE")
        removed["runDate"] = "2026-11-09 00:00:00"
        data = dict(edges=[dict(a="胪岗站", b="盘龙站", is_section=True)])
        attach_maintenance(data, snapshot([removed]))
        self.assertFalse(data["edges"][0]["maintenance"])
        self.assertTrue(data["edges"][0]["is_section"])
        self.assertEqual(len(data["maintenance"]["removed"]), 1)

    def test_unknown_line_and_line_switch_are_unmatched_not_guessed(self):
        data = dict(edges=[dict(a="甲站", b="乙站")])
        attach_maintenance(data, snapshot([record("陌生甲线"), record("陌生甲线开关", "SWITCH")]))
        self.assertEqual(len(data["maintenance"]["unmatched"]), 2)
        self.assertEqual(data["maintenance"]["matched_edges"], 0)

    def test_changed_title_or_unknown_diff_fail_instead_of_guessing(self):
        with self.assertRaises(ValueError):
            normalize_snapshot(snapshot([record(diff="UNRECOGNIZED")]), DAY)
        data = dict(edges=[])
        wrong = record()
        wrong["runDate"] = "2026-11-08 00:00:00"
        with self.assertRaises(ValueError):
            attach_maintenance(data, snapshot([wrong]))

    def test_non_midnight_start_time_is_preserved(self):
        row = record()
        row["startDate"] = "2026-10-03 09:15:00"
        data = dict(edges=[dict(a="胪岗站", b="盘龙站")])
        attach_maintenance(data, snapshot([row]))
        self.assertIn("09:15:00", data["edges"][0]["maintenance"][0]["label"])

    def test_guangxu_a_and_b_use_the_named_plant_not_the_shared_line_initials(self):
        data = dict(edges=[dict(a="广蓄A厂", b="荔西站"), dict(a="广蓄B厂", b="荔西站")])
        attach_maintenance(data, snapshot([record("广蓄B厂蓄荔乙线"), record("未知厂蓄荔甲线")]))
        self.assertEqual(data["edges"][0]["maintenance"], [])
        self.assertEqual(len(data["edges"][1]["maintenance"]), 1)
        self.assertEqual(len(data["maintenance"]["unmatched"]), 1)

    def test_fetch_uses_d_and_previous_calendar_day_with_read_only_get(self):
        request = Mock()
        request.get.return_value = SimpleNamespace(status=200, json=lambda: dict(retCode="T200", data=[record()]))
        result = fetch_snapshot(SimpleNamespace(request=request), DAY)
        self.assertEqual(result["compare_date"], "2026-11-09")
        self.assertEqual(
            request.get.call_args.kwargs["params"],
            dict(runDate="2026-11-10", compareDate="2026-11-09", runType=1, compareType=1),
        )
        request.post.assert_not_called()

    def test_generation_enforces_snapshot_date_and_embeds_overlay(self):
        from src.generate_500kv_blockage_map import generate_blockage_map

        with TemporaryDirectory() as d:
            raw = self.workbook(d, "节点电价2026-11-10")
            topology = Path(d) / "topology.md"
            topology.write_text("## 2. 接线\n### 粤东\n胪岗站-盘龙站\n", encoding="utf-8")
            result = generate_blockage_map(topology, raw, Path(d) / "out", maintenance_data=snapshot([record()]))
            html = result.html_path.read_text(encoding="utf-8")
            self.assertIn("胪盘乙线检修 · 2026-10-03 起", html)
            self.assertIn('"matched_edges": 1', html)
            self.assertIn("maintenancePanel", html)
            self.assertIn("mapPriceMaintenance", html)
            with self.assertRaises(ValueError):
                generate_blockage_map(
                    topology,
                    raw,
                    Path(d) / "out",
                    maintenance_data=dict(snapshot([]), run_date="2026-11-09"),
                )

    def test_relative_cli_input_keeps_its_matching_snapshot(self):
        from run_500kv_analysis import run_many

        with TemporaryDirectory() as d:
            raw = self.workbook(d, "节点电价2026-11-10")
            topology = Path(d) / "topology.md"
            topology.write_text("## 2. 接线\n### 粤东\n胪岗站-盘龙站\n", encoding="utf-8")
            capture = Path(d) / "maintenance.json"
            capture.write_text(json.dumps(snapshot([record()])), encoding="utf-8")
            previous_cwd = os.getcwd()
            os.chdir(d)
            try:
                outputs = run_many(
                    [Path(raw.name)],
                    Path(d) / "out",
                    topology_path=topology,
                    maintenance_json=capture,
                )
            finally:
                os.chdir(previous_cwd)
            self.assertIn('"matched_records": 1', outputs[0].read_text(encoding="utf-8"))

    def test_toolbox_section_command_enables_maintenance_by_default(self):
        toolbox_root = REPO_ROOT / "core"
        if str(toolbox_root) not in sys.path:
            sys.path.insert(0, str(toolbox_root))
        from toolbox import commands
        from toolbox.runtime import ToolPaths

        cmd = commands.section_analysis(
            ToolPaths(REPO_ROOT),
            [Path("sample.xlsx")],
            Path("out"),
            Path("topology.md"),
            80,
        )
        self.assertIn("--fetch-maintenance", cmd)


if __name__ == "__main__":
    unittest.main()
