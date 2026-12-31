from __future__ import annotations

from datetime import date
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import openpyxl
import pandas as pd
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
for extra in (
    ROOT,
    ROOT / "modules/analysis/section_analysis",
    ROOT / "modules/analysis/guangdong_price",
    ROOT / "modules/reports/daily_pdf_parser",
    ROOT / "modules/collectors/power_benefit",
):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from shared.native import excel as tne
from shared.native import workbook as tnw
from shared.trade import node_prices as tnp
from shared.excel import workbook_inspection as twi
from src import deduplicate_500kv_prices as dedup
from gd_pdf_tool import parser as pdf_parser
import update_gdfire_data as gdfire
import update_power_benefit as power_benefit

TOOLBOX_TEST_TAGS = ()


def _write_node_price_book(path: Path, *, conflict=False, bad_item=False, bad_val=False) -> None:
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "2026-12-21"
    ws1.append(["节点名称", "数据项", *tnp.NODE_TIME_SLOTS])
    ws1.append(["粤东海风1号", "日前节点电价" if not bad_item else "电量", *[100.0 + i * 0.25 for i in range(96)]])
    ws1.append(["阳江升压站", "日前节点电价", *[200.0 + i * 0.5 for i in range(96)]])
    if conflict:
        ws1.append(["阳江升压站", "日前节点电价", *[201.0 + i * 0.5 for i in range(96)]])
    else:
        ws1.append(["阳江升压站", "日前节点电价", *[200.0 + i * 0.5 for i in range(96)]])
    ws1.append(["普通220kV站", "日前节点电价", *[999.0 for _ in range(96)]])
    for node, price in zip(tnp.NODE_GROUPS["煤核"], (10.0, 30.0)):
        ws1.append([node, "日前节点电价", *([price] * 96)])
    ws2 = wb.create_sheet("2026.12.21全省")
    ws2.append(["节点名称", "数据项", *tnp.NODE_TIME_SLOTS])
    vals = [350.0 + i * 0.1 for i in range(96)]
    if bad_val:
        vals[10] = "N/A"
    ws2.append(["全省", "日前电价", *vals])
    wb.save(path)
    wb.close()


class NativeP0MigrationsTests(unittest.TestCase):
    def test_node_prices_rust_matches_python_and_errors(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            valid = td / "日前节点电价查询(2026-12-21).xlsx"
            _write_node_price_book(valid)
            with patch.dict(os.environ, {"TOOLBOX_DOMAIN_BACKEND": "python"}):
                py_res = tnp.parse_node_prices(valid)
            with patch.dict(os.environ, {"TOOLBOX_DOMAIN_BACKEND": "rust"}):
                rs_res = tnp.parse_node_prices(valid)
            self.assertEqual(rs_res, py_res)
            self.assertEqual(rs_res.group_prices, {"煤核": [20.0] * 96})
            self.assertEqual(rs_res.group_counts, {"煤核": 2, "气机": 0, "光伏": 0, "清远": 0})

            for name, kwargs in (
                ("conflict", {"conflict": True}),
                ("bad_item", {"bad_item": True}),
                ("bad_val", {"bad_val": True}),
            ):
                p = td / f"日前节点电价查询_{name}(2026-12-21).xlsx"
                _write_node_price_book(p, **kwargs)
                with patch.dict(os.environ, {"TOOLBOX_DOMAIN_BACKEND": "python"}):
                    with self.assertRaises(ValueError) as py_err:
                        tnp.parse_node_prices(p)
                with patch.dict(os.environ, {"TOOLBOX_DOMAIN_BACKEND": "rust"}):
                    with self.assertRaises(ValueError) as rs_err:
                        tnp.parse_node_prices(p)
                self.assertEqual(str(rs_err.exception), str(py_err.exception))

    def test_500kv_dedupe_voltage_priority_parity(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            topo = td / "topo.md"
            topo.write_text("## 1. 节点\n广南、增城\n## 2. 线路\n### 珠三角\n广南-增城\n", encoding="utf-8")
            raw = td / "日前节点电价查询.xlsx"
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "2026-12-21"
            ws.append(["节点名称", "数据项", "00:00", "00:15"])
            ws.append(["广南站", "节点电价", 100.0, 200.0])
            ws.append(["500kV广南变220kV#1", "节点电价", 999.0, 999.0])
            ws.append(["广南500kV_1母", "节点电价", 300.0, 400.0])
            ws.append(["广南500kV_2母", "节点电价", 320.0, 440.0])
            ws.append(["增城变", "节点电价", 250.0, 260.0])
            ws.append(["增城220kV站", "节点电价", 888.0, 888.0])
            ws.append(["1500kV测试站", "节点电价", 777.0, 777.0])
            wb.save(raw)
            wb.close()

            with patch.dict(os.environ, {"TOOLBOX_DOMAIN_BACKEND": "python", "TOOLBOX_500KV_BACKEND": "python"}):
                py_res = dedup.process_workbook(raw, td / "py.xlsx", topo, return_cleaned=True)
            with patch.dict(os.environ, {"TOOLBOX_DOMAIN_BACKEND": "rust", "TOOLBOX_500KV_BACKEND": "rust"}):
                rs_res = dedup.process_workbook(raw, td / "rs.xlsx", topo, return_cleaned=True)

            self.assertEqual((rs_res.kept_rows, rs_res.removed_rows, rs_res.processed_sheets),
                             (py_res.kept_rows, py_res.removed_rows, py_res.processed_sheets))
            self.assertEqual(rs_res.raw_stats, {"rows": 7, "sheets": 1})
            py_rows = [tuple(r) for r in py_res.cleaned.worksheets[0].iter_rows(values_only=True)]
            rs_rows = [tuple(r) for r in rs_res.cleaned.worksheets[0].iter_rows(values_only=True)]
            self.assertEqual(rs_rows, py_rows)

            # Non-topology mode also enforces final voltage == 500
            with patch.dict(os.environ, {"TOOLBOX_DOMAIN_BACKEND": "python", "TOOLBOX_500KV_BACKEND": "python"}):
                py_nt = dedup.process_workbook(raw, td / "py_nt.xlsx", None, return_cleaned=True)
            with patch.dict(os.environ, {"TOOLBOX_DOMAIN_BACKEND": "rust", "TOOLBOX_500KV_BACKEND": "rust"}):
                rs_nt = dedup.process_workbook(raw, td / "rs_nt.xlsx", None, return_cleaned=True)
            self.assertEqual((rs_nt.kept_rows, rs_nt.removed_rows), (py_nt.kept_rows, py_nt.removed_rows))
            self.assertEqual(
                [tuple(r) for r in rs_nt.cleaned.worksheets[0].iter_rows(values_only=True)],
                [tuple(r) for r in py_nt.cleaned.worksheets[0].iter_rows(values_only=True)],
            )

    def test_forecast_write_large_xlsx_native_readback_parity(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            df = pd.DataFrame({
                "日期": [date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 3)],
                "时刻": ["00:00", "00:15", "23:45"],
                "日前节点电价": [312.5, np.nan, 405.25],
                "统调负荷预测": [80000.0, 81000.0, 82000.0],
            })
            # Create template with custom number formats
            fmt_src = td / "template.xlsx"
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "整合数据"
            ws.append(list(df.columns))
            ws.append([date(2026, 1, 1), "00:00", 300.0, 75000.0])
            ws["A2"].number_format = "yyyy-mm-dd"
            ws["C2"].number_format = "0.00"
            wb.save(fmt_src)
            wb.close()

            out_rust = td / "out_rust.xlsx"
            out_py = td / "out_py.xlsx"
            with patch.dict(os.environ, {"TOOLBOX_DOMAIN_BACKEND": "rust", "TOOLBOX_XLSX_BACKEND": "rust"}):
                gdfire.write_large_xlsx(df, out_rust, "整合数据", format_source=fmt_src)
            with patch.dict(os.environ, {"TOOLBOX_DOMAIN_BACKEND": "python", "TOOLBOX_XLSX_BACKEND": "python"}):
                gdfire.write_large_xlsx(df, out_py, "整合数据", format_source=fmt_src)

            self.assertTrue(out_rust.is_file())
            self.assertTrue(out_py.is_file())
            # Verify read_snapshots detects mismatched expected values
            bad_df = df.copy()
            bad_df.iloc[0, 2] = 999.0
            layout = gdfire.workbook_layout(fmt_src)
            with patch.dict(os.environ, {"TOOLBOX_DOMAIN_BACKEND": "rust"}):
                with self.assertRaises(RuntimeError):
                    gdfire._verify_large_xlsx_native(out_rust, bad_df, "整合数据", layout)

    def test_inspection_merge_border_detection_preserved_after_pruning(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            p = td / "merged.xlsx"
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "12月"
            ws["A1"] = "日期"
            ws["B1"] = "时段"
            ws["C1"] = "指标"
            ws["C3"] = 1.0
            ws["D4"] = 2.0
            ws.merge_cells("C3:D4")
            wb.save(p)
            wb.close()
            with patch.dict(os.environ, {"TOOLBOX_DOMAIN_BACKEND": "rust"}):
                with self.assertRaises(twi.UnsupportedInspection):
                    twi.load_inspection_pair(
                        p, columns=(1, 2, 3), target_columns=(3,), sheet_filter=lambda n: n == "12月"
                    )

    def test_power_benefit_planned_changes_deduplicates_points24(self):
        day = date(2026, 12, 21)
        field_key = next(iter(power_benefit.FIELDS))
        cells = tuple(
            power_benefit.CellTarget("12月", f"C{h + 3}", day, h, field_key, "0.00", 1)
            for h in range(24)
        )
        plan = power_benefit.WorkbookPlan(path=Path("dummy.xlsx"), station="归湖", cells=cells, fingerprint=(0, 0))
        series = {day: {field_key: tuple(float(h) for h in range(24))}}
        calls = 0
        orig = power_benefit.points24

        def spy(*args, **kwargs):
            nonlocal calls
            calls += 1
            return orig(*args, **kwargs)

        with patch.object(power_benefit, "points24", side_effect=spy):
            expectations, changes = power_benefit.planned_workbook_changes(plan, series)
        self.assertEqual(calls, 1)
        self.assertEqual(len(expectations), 24)
        self.assertEqual(len(changes["12月"]), 24)

    def test_pdf_chart_pixels_path_matches_python_and_cleans_temp(self):
        img = Image.new("RGB", (1400, 1100), (255, 255, 255))
        with patch.dict(os.environ, {"TOOLBOX_DOMAIN_BACKEND": "python"}):
            py_score = pdf_parser._score_quote_chart_candidate(img)
        captured = []
        orig_invoke = pdf_parser._invoke_native_domain

        def spy(domain, action, payload):
            captured.append(dict(payload))
            return orig_invoke(domain, action, payload)

        with patch.dict(os.environ, {"TOOLBOX_DOMAIN_BACKEND": "rust"}), patch.object(
            pdf_parser, "_invoke_native_domain", side_effect=spy
        ):
            rs_score = pdf_parser._score_quote_chart_candidate(img)
        self.assertEqual(rs_score, py_score)
        self.assertEqual(len(captured), 1)
        self.assertIn("pixels_path", captured[0])
        self.assertFalse(Path(captured[0]["pixels_path"]).exists())

    def test_capabilities_caching_avoids_repeat_oneshot(self):
        import subprocess as sp
        tnw._TRANSACTION_CACHE.clear()
        tne._STREAM_CAPABILITY_CACHE.clear()
        with patch.dict(os.environ, {"TOOLBOX_DOMAIN_BACKEND": "rust", "TOOLBOX_XLSX_BACKEND": "rust"}):
            self.assertTrue(tnw.transaction_available())
            self.assertEqual(len(tnw._TRANSACTION_CACHE), 1)
            with patch.object(sp, "run", side_effect=AssertionError("should use cache")):
                self.assertTrue(tnw.transaction_available())
            with tne.excel_session():
                tne.call(tne.native_binary(), "workbook", "", payload={"action": "capabilities"})
            self.assertEqual(len(tne._STREAM_CAPABILITY_CACHE), 1)
            with patch.object(sp, "run", side_effect=AssertionError("should use stream cache")):
                with tne.excel_session():
                    res = tne.call(tne.native_binary(), "workbook", "", payload={"action": "capabilities"})
                    self.assertTrue(res["result"]["read_snapshots"])


if __name__ == "__main__":
    unittest.main()
