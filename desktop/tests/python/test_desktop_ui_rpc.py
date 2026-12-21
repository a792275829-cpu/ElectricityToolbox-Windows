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
        self.assertEqual(len(ids), 16)
        self.assertIn("online-energy", ids)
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


if __name__ == "__main__":
    unittest.main()
