"""Unit tests for desktop UI RPCs (ui.*, health.startup, task.retry, wps.recovery)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "电力工具箱"), str(ROOT / "desktop/python")]

TOOLBOX_TEST_TAGS = ()

from toolbox.service import ToolboxService
from toolbox.tasks.models import TaskSnapshot, TaskState
from toolbox.wps_recovery import _path as pending_path


class DesktopUIRpcTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.data_root = Path(self.temp.name) / "data"
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.env_patch = patch.dict(os.environ, {"TOOLBOX_DATA_ROOT": str(self.data_root)})
        self.env_patch.start()
        self.service = ToolboxService(ROOT)

    def tearDown(self) -> None:
        self.service.call("shutdown", {"cancel": True})
        self.env_patch.stop()
        self.temp.cleanup()

    def test_bootstrap_and_navigation_save(self) -> None:
        boot = self.service.call("ui.bootstrap", {})
        ids = {tool["id"] for tool in boot["catalog"]}
        self.assertEqual(len(ids), 17)
        self.assertIn("online-energy", ids)
        self.assertIn("power-adjust", ids)
        self.assertIn("wps-writer", ids)
        self.assertIn("initial", boot)
        self.assertIn("directories", boot)
        self.assertTrue(boot["version"])

        self.assertTrue(self.service.call("ui.navigation.save", {"tool_id": "market-report"}))
        boot2 = self.service.call("ui.bootstrap", {})
        self.assertEqual(boot2["last_tool"], "market-report")
        with self.assertRaisesRegex(ValueError, "未知工具"):
            self.service.call("ui.navigation.save", {"tool_id": "no-such-tool"})

    def test_date_normalize_and_wps_region_validate(self) -> None:
        self.assertEqual(self.service.call("ui.date.normalize", {"value": "2026/12/5"}), "2026-12-05")
        self.assertEqual(
            self.service.call(
                "ui.wps.region.validate",
                {
                    "source_sheet": "Sheet1",
                    "source_start": "A1",
                    "source_end": "C10",
                    "target_sheet": "目标",
                    "target_start": "B2",
                    "target_end": "D11",
                },
            ),
            {},
        )
        errors = self.service.call(
            "ui.wps.region.validate",
            {
                "source_sheet": "",
                "source_start": "C5",
                "source_end": "A1",
                "target_sheet": "Sheet1",
                "target_start": "BAD",
                "target_end": "B2",
            },
        )
        self.assertIn("source_sheet", errors)
        self.assertIn("source_end", errors)
        self.assertIn("target_start", errors)

    def test_dialog_remember_and_logs_save_and_diagnostics(self) -> None:
        target = self.data_root / "sample.xlsx"
        target.write_bytes(b"placeholder")
        self.assertTrue(
            self.service.call(
                "ui.dialog.remember",
                {"key": "market-table.workbook", "path": str(target)},
            )
        )
        log_path = Path(
            self.service.call(
                "ui.logs.save",
                {"tool_id": "online-energy", "text": "password=topsecret\nline2"},
            )
        )
        self.assertTrue(log_path.is_file())
        content = log_path.read_text(encoding="utf-8")
        self.assertNotIn("topsecret", content)

        diag = self.service.call("ui.diagnostics", {"path": str(target)})
        self.assertIn("summary", diag)
        self.assertIn("issues", diag)
        self.assertIn("errors", diag)
        self.assertIn("warnings", diag)

    def test_health_startup_online_energy_settings_and_updates_page_guard(self) -> None:
        health = self.service.call("health.startup", {})
        self.assertTrue(health["version"])
        settings = self.service.call("online_energy.settings", {})
        self.assertIn("output_dir", settings)
        self.assertIn("output_exists", settings)
        with self.assertRaisesRegex(ValueError, "发布页面地址无效"):
            self.service.call("ui.updates.page", {"url": "https://example.com/evil"})

    def test_task_retry_and_wps_recovery(self) -> None:
        snap = TaskSnapshot(
            task_id="t1",
            name="测试任务",
            state=TaskState.FAILED,
            replay={"tool_id": "online-energy", "action": "run", "values": {"start_date": "2026-12-01", "end_date": "2026-12-01"}},
        )
        with patch.object(self.service.registry, "snapshot", return_value=snap):
            retried = self.service.call("task.retry", {"task_id": "t1"})
        self.assertEqual(retried["tool_id"], "online-energy")
        cancelled = TaskSnapshot(task_id="t3", name="已取消", state=TaskState.CANCELLED, replay=snap.replay)
        pending = TaskSnapshot(task_id="t4", name="待核对", state=TaskState.FAILED, replay=snap.replay,
                               pending_verification=True)
        external = TaskSnapshot(task_id="t5", name="上传", state=TaskState.FAILED,
                                replay={"tool_id": "group-upload", "action": "run", "values": {}})
        with patch.object(self.service.registry, "snapshot", return_value=cancelled):
            self.assertEqual(self.service.call("task.retry", {"task_id": "t3"}), retried)
        for blocked in (pending, external):
            with patch.object(self.service.registry, "snapshot", return_value=blocked):
                with self.assertRaisesRegex(ValueError, "请先核对"):
                    self.service.call("task.retry", {"task_id": blocked.task_id})

        wps_snap = TaskSnapshot(
            task_id="t2",
            name="WPS写入",
            state=TaskState.FAILED,
            replay={"tool_id": "wps-writer", "action": "run", "values": {}},
        )
        with patch.object(self.service.registry, "snapshot", return_value=wps_snap):
            with self.assertRaisesRegex(ValueError, "不能整批重试"):
                self.service.call("task.retry", {"task_id": "t2"})

        self.assertIsNone(self.service.call("wps.recovery", {"config": {"configs": []}}))
        pending = pending_path(self.service.paths)
        pending.parent.mkdir(parents=True, exist_ok=True)
        pending.write_text(
            json.dumps(
                {
                    "revision": "rev-1",
                    "targets": [
                        {
                            "label": "target-a",
                            "state": "unknown",
                            "keys": ["k1"],
                            "names": ["配置1"],
                            "ranges": ["Sheet1!A1:B2"],
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        view = self.service.call("wps.recovery", {"config": {"configs": []}})
        self.assertEqual(view["revision"], "rev-1")
        self.assertEqual(view["targets"][0]["indexes"], [])
        self.assertTrue(
            self.service.call("wps.review", {"revision": "rev-1", "reviewed": True})
        )
        self.assertFalse(pending.exists())

    def test_report_match_ignores_non_workbook_form_values(self) -> None:
        """GPUI passes the full report form values (including boolean checkboxes) as paths."""
        from datetime import date

        downloads = self.data_root / "downloads"
        downloads.mkdir(parents=True, exist_ok=True)
        day_ahead = downloads / "2026.12.23出清情况.xlsx"
        online = downloads / "2026.12.22出清情况.xlsx"
        stale_daily = downloads / "2026.12.20出清情况.xlsx"
        for file_path in (day_ahead, online, stale_daily):
            file_path.write_bytes(b"placeholder")

        fake_scan = {
            date(2026, 12, 23): day_ahead,
            date(2026, 12, 22): online,
        }
        with patch("toolbox.file_rules.scan_clearing_files", return_value=fake_scan):
            result = self.service.call(
                "ui.report.match",
                {
                    "report_date": "2026/12/23",
                    "paths": {
                        "report_date": "2026/12/23",
                        "online_workbook": "",
                        "day_ahead_workbook": "",
                        "daily_workbook": str(stale_daily),
                        "template_report": str(downloads / "2026.12.19模板.docx"),
                        "fetch_data": True,
                        "generate_word": True,
                    },
                },
            )

        self.assertEqual(result["day"], "2026-12-23")
        self.assertEqual(
            result["matched"],
            {
                "online_workbook": str(online),
                "day_ahead_workbook": str(day_ahead),
            },
        )
        self.assertEqual(
            result["existing"],
            {
                "daily_workbook": {
                    "path": str(stale_daily),
                    "date": "2026-12-20",
                }
            },
        )


if __name__ == "__main__":
    unittest.main()
