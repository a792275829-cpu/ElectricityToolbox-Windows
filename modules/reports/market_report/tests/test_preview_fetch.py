"""Offline tests for market-report preview fetch, snapshot cache, and reuse-preview pipeline."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

TOOLBOX_TEST_TAGS = ()
TOOL_DIR = Path(__file__).resolve().parents[1]
ROOT = TOOL_DIR.parents[2]
for entry in (str(ROOT), str(TOOL_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from gd_power_report import pipeline as PIPELINE  # noqa: E402
from gd_power_report import preview_fetch as PREVIEW  # noqa: E402
from gd_power_report.collector import market as MARKET_COLLECTOR  # noqa: E402
from gd_power_report.config import AppConfig  # noqa: E402
from shared.native.excel import native_binary  # noqa: E402


def _sample_website_raw(analysis_date: date) -> dict:
    return {
        "analysis_date": (analysis_date.fromordinal(analysis_date.toordinal() - 2)).isoformat(),
        "errors": {},
        "market_day_ahead_cards": [
            {"label": "统调负荷峰值", "value": 10000.500000000002, "comparison_value": 9800.1, "delta": 200.4, "unit": "万千瓦", "pending": False},
            {"label": "统调负荷谷值", "value": 5200.0, "comparison_value": 5100.0, "delta": 100.0, "unit": "万千瓦", "pending": False},
            {"label": "省内A类电源", "value": 3100.0, "comparison_value": 3000.0, "delta": 100.0, "unit": "万千瓦", "pending": False},
            {"label": "地方电源出力", "value": 1200.0, "comparison_value": 1150.0, "delta": 50.0, "unit": "万千瓦", "pending": False},
            {"label": "西电东送电力", "value": 2500.0, "comparison_value": 2400.0, "delta": 100.0, "unit": "万千瓦", "pending": False},
            {"label": "B类竞价空间", "value": 4500.0, "comparison_value": 4300.0, "delta": 200.0, "unit": "万千瓦", "pending": False},
            {"label": "检修容量", "value": 600.0, "comparison_value": 550.0, "delta": 50.0, "unit": "万千瓦", "pending": False},
            {
                "label": "市场开机",
                "value": 120.0,
                "delta": 3.0,
                "unit": "台",
                "pending": False,
                "thermal_breakdown": {
                    "basis": "coal_mode_gas_1900",
                    "coal": 100.0,
                    "coal_comparison": 98.0,
                    "coal_delta": 2.0,
                    "coal_mode_frequency": 14,
                    "coal_mode_hours": [0, 1, 2],
                    "gas": 20.0,
                    "gas_comparison": 19.0,
                    "gas_delta": 1.0,
                    "gas_hour_index": 19,
                    "gas_comparison_hour_index": 19,
                },
            },
        ],
        "market_realtime_cards": [
            {"label": "统调实际负荷峰值", "value": 9900.0, "comparison_value": 9850.0, "delta": 50.0, "unit": "万千瓦", "pending": False},
            {"label": "统调实际负荷谷值", "value": 5000.0, "comparison_value": 4950.0, "delta": 50.0, "unit": "万千瓦", "pending": False},
            {"label": "省内A类电源", "value": 3050.0, "comparison_value": 3000.0, "delta": 50.0, "unit": "万千瓦", "pending": False},
            {"label": "地方电源出力", "value": 1180.0, "comparison_value": 1160.0, "delta": 20.0, "unit": "万千瓦", "pending": False},
            {"label": "西电东送电力", "value": 2450.0, "comparison_value": 2400.0, "delta": 50.0, "unit": "万千瓦", "pending": False},
            {"label": "B类竞价空间", "value": 4400.0, "comparison_value": 4350.0, "delta": 50.0, "unit": "万千瓦", "pending": False},
            {"label": "检修容量", "value": 580.0, "comparison_value": 580.0, "delta": 0.0, "unit": "万千瓦", "pending": False},
            {
                "label": "在线机组数",
                "value": 118.0,
                "delta": -2.0,
                "unit": "台",
                "pending": False,
                "thermal_breakdown": {
                    "basis": "coal_mode_gas_1900",
                    "coal": 99.0,
                    "coal_comparison": 100.0,
                    "coal_delta": -1.0,
                    "coal_mode_frequency": 10,
                    "gas": 19.0,
                    "gas_comparison": 20.0,
                    "gas_delta": -1.0,
                    "gas_hour_index": 19,
                    "gas_comparison_hour_index": 19,
                },
            },
        ],
    }


def _dummy_report(report_date: date, da_price: float, rt_price: float) -> dict:
    return {
        "report_date": report_date.isoformat(),
        "report_date_label": f"{report_date.month}月{report_date.day}日",
        "source_path": "dummy.xlsx",
        "warnings": [],
        "market": {
            "day_ahead": [
                {"label": "全省日前均价", "value": da_price, "unit": "元/兆瓦时", "delta": None, "pending": False},
                {"label": "必开机组容量", "value": 111.0, "unit": "万千瓦", "delta": None, "pending": False},
            ],
            "realtime": [
                {"label": "全省实时均价", "value": rt_price, "unit": "元/兆瓦时", "delta": None, "pending": False},
            ],
        },
        "operations": {"dates": [f"{report_date.month}月{report_date.day}日"], "rows": []},
        "day_ahead": {"cards": [], "series": {}},
        "realtime": {
            "cards": [{"label": "实时出清电量", "value": 100.0, "unit": "万千瓦时", "pending": False}],
            "series": {},
        },
        "strategies": [],
        "appendices": {"day_ahead": {}, "realtime": {}},
    }


class PreviewFetchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="market-preview-test-")
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name)
        self.config = AppConfig(workspace=self.workspace)
        self.day = date(2026, 10, 15)
        self.day_file = self.workspace / "day.xlsx"
        self.prev_file = self.workspace / "prev.xlsx"
        self.d2_file = self.workspace / "d2.xlsx"
        for f in (self.day_file, self.prev_file, self.d2_file):
            f.write_bytes(b"placeholder")

    def _mock_parse_daily(self, path, **_kwargs):
        if Path(path).resolve() == self.day_file.resolve():
            return _dummy_report(self.day, da_price=320.5, rt_price=305.0)
        return _dummy_report(date(2026, 10, 13), da_price=310.0, rt_price=315.25)

    def _mock_parse_prev(self, _path):
        return {
            "report_date": "2026-10-14",
            "report_date_label": "10月14日",
            "source_path": str(self.prev_file),
            "warnings": [],
            "operations": {},
            "market_cards": [
                {"label": "全省日前均价", "value": 312.0, "unit": "元/兆瓦时", "pending": False}
            ],
            "cards": [],
        }

    def test_full_preview_fetch_populates_9_fields_and_writes_cache(self):
        raw = _sample_website_raw(self.day)
        with (
            mock.patch.object(PREVIEW, "_credentials_configured", return_value=True),
            mock.patch.object(PREVIEW, "parse_daily_report_workbook", side_effect=self._mock_parse_daily),
            mock.patch.object(PREVIEW, "parse_day_ahead_comparison_workbook", side_effect=self._mock_parse_prev),
            mock.patch.object(PREVIEW, "collect_realtime_market_comparison", return_value=raw) as collect_mock,
        ):
            result = PREVIEW.fetch_market_preview(
                self.config,
                self.day,
                day_report=self.day_file,
                previous_report=self.prev_file,
                d2_report=self.d2_file,
            )

        self.assertTrue(result["website_fetched"])
        self.assertEqual(result["warnings"], [])
        self.assertTrue(collect_mock.call_args.kwargs["allow_partial_market"])
        da = result["data"]["day_ahead"]
        rt = result["data"]["realtime"]
        self.assertEqual(da["load"]["value"], 10000.5)
        self.assertEqual(da["coal"], {"value": 100, "comparison": 98})
        self.assertIsInstance(da["coal"]["value"], int)
        self.assertEqual(da["price"], {"value": 320.5, "comparison": 312.0})
        self.assertEqual(rt["price"], {"value": 315.25, "comparison": 310.0})

        cached = PREVIEW.load_preview_cache(self.config, self.day)
        self.assertIsNotNone(cached)
        self.assertEqual(cached["report_date"], "2026-10-15")
        self.assertEqual(len(cached["market_day_ahead_cards"]), 8)
        self.assertIsNone(PREVIEW.load_preview_cache(self.config, date(2026, 10, 16)))

    def test_partial_website_failure_and_missing_workbooks_preserve_remaining_data(self):
        partial_raw = {
            "analysis_date": "2026-10-13",
            "errors": {"day_ahead_market_board": "HTTP 500"},
            "market_day_ahead_cards": [
                {"label": "统调负荷峰值", "value": 9000.0, "comparison_value": 8900.0, "pending": False},
                {"label": "检修容量", "value": None, "comparison_value": None, "pending": True},
            ],
            "market_realtime_cards": [],
        }
        with (
            mock.patch.object(PREVIEW, "_credentials_configured", return_value=True),
            mock.patch.object(PREVIEW, "parse_daily_report_workbook", side_effect=self._mock_parse_daily),
            mock.patch.object(PREVIEW, "collect_realtime_market_comparison", return_value=partial_raw),
        ):
            result = PREVIEW.fetch_market_preview(
                self.config,
                self.day,
                day_report=self.day_file,
                previous_report=None,
                d2_report=None,
            )

        self.assertEqual(result["data"]["day_ahead"]["load"], {"value": 9000.0, "comparison": 8900.0})
        self.assertNotIn("maintenance", result["data"]["day_ahead"])
        self.assertEqual(result["data"]["day_ahead"]["price"], {"value": 320.5})
        self.assertNotIn("price", result["data"]["realtime"])
        joined = "\n".join(result["warnings"])
        self.assertIn("D-1 日收益表", joined)
        self.assertIn("D-2 日收益表", joined)
        self.assertIn("日前市场看板", joined)

    def test_missing_credentials_skips_website_and_keeps_local_prices(self):
        with (
            mock.patch.object(PREVIEW, "_credentials_configured", return_value=False),
            mock.patch.object(PREVIEW, "parse_daily_report_workbook", side_effect=self._mock_parse_daily),
            mock.patch.object(PREVIEW, "parse_day_ahead_comparison_workbook", side_effect=self._mock_parse_prev),
            mock.patch.object(PREVIEW, "collect_realtime_market_comparison") as collect_mock,
        ):
            result = PREVIEW.fetch_market_preview(
                self.config,
                self.day,
                day_report=self.day_file,
                previous_report=self.prev_file,
                d2_report=self.d2_file,
            )

        collect_mock.assert_not_called()
        self.assertFalse(result["website_fetched"])
        self.assertIn("未配置清能网站账号", result["warnings"][0])
        self.assertEqual(result["data"]["day_ahead"]["price"], {"value": 320.5, "comparison": 312.0})
        self.assertIsNone(PREVIEW.load_preview_cache(self.config, self.day))

    def test_cancel_event_releases_lock_and_closes_browser_context(self):
        lock_state = {"entered": False, "exited": False}
        context_state = {"closed": False}
        cancel = threading.Event()

        class FakeLock:
            def __enter__(self):
                lock_state["entered"] = True
                return self

            def __exit__(self, *_exc):
                lock_state["exited"] = True
                return False

        class FakeContext:
            def __init__(self):
                self.request = SimpleNamespace(get=self._get)

            def _get(self, *_args, **_kwargs):
                cancel.set()
                raise AssertionError("should not continue after cancel")

            def close(self):
                context_state["closed"] = True

        fake_legacy = SimpleNamespace(
            AuthStateLock=FakeLock,
            BASE_URL="https://example.invalid",
            load_config=lambda: SimpleNamespace(headless=True, username="u", password="p"),
            ensure_login=lambda _ctx, _cfg: cancel.set(),
        )

        @contextmanager
        def fake_playwright():
            yield object()

        with (
            mock.patch.object(MARKET_COLLECTOR, "load_toolbox_auth_module", return_value=fake_legacy),
            mock.patch.object(MARKET_COLLECTOR, "sync_playwright", side_effect=fake_playwright),
            mock.patch.object(MARKET_COLLECTOR, "launch_read_context", return_value=FakeContext()),
        ):
            with self.assertRaises(MARKET_COLLECTOR.MarketFetchCancelled):
                MARKET_COLLECTOR.collect_realtime_market_comparison(
                    self.config,
                    date(2026, 10, 13),
                    day_ahead_date=self.day,
                    allow_partial_market=True,
                    cancel_event=cancel,
                )

        self.assertTrue(lock_state["entered"])
        self.assertTrue(lock_state["exited"])
        self.assertTrue(context_state["closed"])


@unittest.skipUnless(native_binary() is not None, "requires Rust toolbox-price-xlsx binary")
class ReusePreviewPipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="market-pipeline-reuse-")
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name)
        self.config = AppConfig(workspace=self.workspace)
        self.day = date(2026, 10, 15)
        self.day_file = self.workspace / "day.xlsx"
        self.prev_file = self.workspace / "prev.xlsx"
        self.d2_file = self.workspace / "d2.xlsx"
        for f in (self.day_file, self.prev_file, self.d2_file):
            f.write_bytes(b"placeholder")

    def _run_with_stubs(self, *, manual_market, reuse_preview, website_raw=None):
        captured: dict = {}

        def _write_minimal_pdf(path: Path) -> None:
            from pypdf import PdfWriter
            writer = PdfWriter()
            writer.add_blank_page(width=200, height=200)
            with path.open("wb") as stream:
                writer.write(stream)

        def fake_render(run_dir: Path, report: dict, _progress):
            captured["report"] = report
            preview_pdf = run_dir / "preview.pdf"
            print_pdf = run_dir / "print.pdf"
            _write_minimal_pdf(preview_pdf)
            _write_minimal_pdf(print_pdf)
            return run_dir / "preview.html", preview_pdf, print_pdf

        def fake_daily(path, **_kwargs):
            if Path(path).resolve() == self.day_file.resolve():
                return _dummy_report(self.day, da_price=320.5, rt_price=305.0)
            return _dummy_report(date(2026, 10, 13), da_price=310.0, rt_price=315.25)

        fake_prev = {
            "report_date": "2026-10-14",
            "report_date_label": "10月14日",
            "source_path": str(self.prev_file),
            "warnings": [],
            "operations": {},
            "market_cards": [{"label": "全省日前均价", "value": 312.0, "unit": "元/兆瓦时", "pending": False}],
            "cards": [],
        }

        with (
            mock.patch.object(PIPELINE, "parse_daily_report_workbook", side_effect=fake_daily),
            mock.patch.object(PIPELINE, "parse_day_ahead_comparison_workbook", return_value=fake_prev),
            mock.patch.object(PIPELINE, "parse_realtime_unit_workbook", return_value={"source_path": str(self.d2_file)}),
            mock.patch.object(PIPELINE, "summarize_realtime_units", return_value=[{"realtime": 100.0}]),
            mock.patch.object(PIPELINE, "read_full_day_clearing_table", return_value={"pending": False}),
            mock.patch.object(PIPELINE, "_render_concise_outputs", side_effect=fake_render),
            mock.patch.object(
                PIPELINE,
                "collect_realtime_market_comparison",
                return_value=website_raw or _sample_website_raw(self.day),
            ) as collect_mock,
        ):
            PIPELINE.run_pipeline(
                self.config,
                self.day,
                self.day_file,
                comparison_clearing_xlsx_path=self.prev_file,
                realtime_detail_xlsx_path=self.d2_file,
                manual_market=manual_market,
                reuse_preview=reuse_preview,
            )
        return captured["report"], collect_mock

    def test_reuse_preview_skips_website_fetch_and_overrides_modified_values(self):
        PREVIEW.save_preview_cache(self.config, self.day, _sample_website_raw(self.day))
        # User modified day_ahead load (10000.5 -> 10123.4), coal (100 -> 102), and realtime price (315.25 -> 330.0);
        # left gas unchanged (20 / 19) and omitted day_ahead price (must stay workbook 320.5 / 312.0).
        manual = {
            "report_date": "2026-10-15",
            "day_ahead": {
                "load": {"value": 10123.4, "comparison": 9800.1},
                "aclass": {"value": 3100.0, "comparison": 3000.0},
                "local": {"value": 1200.0, "comparison": 1150.0},
                "west": {"value": 2500.0, "comparison": 2400.0},
                "bclass": {"value": 4500.0, "comparison": 4300.0},
                "maintenance": {"value": 600.0, "comparison": 550.0},
                "coal": {"value": 102, "comparison": 98},
                "gas": {"value": 20, "comparison": 19},
            },
            "realtime": {
                "load": {"value": 9900.0, "comparison": 9850.0},
                "aclass": {"value": 3050.0, "comparison": 3000.0},
                "local": {"value": 1180.0, "comparison": 1160.0},
                "west": {"value": 2450.0, "comparison": 2400.0},
                "bclass": {"value": 4400.0, "comparison": 4350.0},
                "maintenance": {"value": 580.0, "comparison": 580.0},
                "coal": {"value": 99, "comparison": 100},
                "gas": {"value": 19, "comparison": 20},
                "price": {"value": 330.0, "comparison": 310.0},
            },
        }
        report, collect_mock = self._run_with_stubs(manual_market=manual, reuse_preview=True)
        collect_mock.assert_not_called()

        da_cards = {c["label"]: c for c in report["market"]["day_ahead"]}
        rt_cards = {c["label"]: c for c in report["market"]["realtime"]}
        self.assertEqual(da_cards["统调负荷峰值"]["value"], 10123.4)
        self.assertEqual(da_cards["统调负荷峰值"]["value_source_kind"], "manual")
        self.assertEqual(da_cards["统调负荷谷值"]["value"], 5200.0)
        self.assertEqual(da_cards["全省日前均价"]["value"], 320.5)
        self.assertAlmostEqual(da_cards["全省日前均价"]["delta"], 8.5)
        tb = da_cards["市场开机"]["thermal_breakdown"]
        self.assertEqual(tb["coal"], 102.0)
        self.assertEqual(tb["gas"], 20.0)
        self.assertEqual(tb["gas_hour_index"], 19)
        self.assertNotIn("coal_mode_frequency", tb)
        self.assertEqual(rt_cards["全省实时均价"]["value"], 330.0)
        self.assertAlmostEqual(rt_cards["全省实时均价"]["delta"], 20.0)

    def test_direct_run_without_preview_still_fetches_website(self):
        report, collect_mock = self._run_with_stubs(manual_market=None, reuse_preview=False)
        collect_mock.assert_called_once()
        da_cards = {c["label"]: c for c in report["market"]["day_ahead"]}
        self.assertAlmostEqual(da_cards["统调负荷峰值"]["value"], 10000.5)

    def test_reuse_preview_without_cache_uses_offline_manual_entries(self):
        # No preview_cache.json present; user entered all fields offline and saved preview.
        manual = {
            "report_date": "2026-10-15",
            "day_ahead": {
                "load": {"value": 9500.0, "comparison": 9400.0},
                "aclass": {"value": 3000.0, "comparison": 2950.0},
                "local": {"value": 1100.0, "comparison": 1080.0},
                "west": {"value": 2300.0, "comparison": 2250.0},
                "bclass": {"value": 4200.0, "comparison": 4100.0},
                "maintenance": {"value": 500.0, "comparison": 480.0},
                "coal": {"value": 95, "comparison": 94},
                "gas": {"value": 18, "comparison": 18},
            },
            "realtime": {
                "load": {"value": 9300.0, "comparison": 9250.0},
                "aclass": {"value": 2900.0, "comparison": 2880.0},
                "local": {"value": 1050.0, "comparison": 1040.0},
                "west": {"value": 2200.0, "comparison": 2180.0},
                "bclass": {"value": 4000.0, "comparison": 3950.0},
                "maintenance": {"value": 470.0, "comparison": 470.0},
                "coal": {"value": 92, "comparison": 93},
                "gas": {"value": 17, "comparison": 18},
            },
        }
        report, collect_mock = self._run_with_stubs(manual_market=manual, reuse_preview=True)
        collect_mock.assert_not_called()
        da_cards = {c["label"]: c for c in report["market"]["day_ahead"]}
        rt_cards = {c["label"]: c for c in report["market"]["realtime"]}
        self.assertEqual(da_cards["统调负荷峰值"]["value"], 9500.0)
        self.assertEqual(da_cards["全省日前均价"]["value"], 320.5)
        self.assertEqual(rt_cards["全省实时均价"]["value"], 315.25)


if __name__ == "__main__":
    unittest.main()
