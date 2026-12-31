"""Parity and contract tests for Round 22 (P2-1) Rust migrations."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from openpyxl import Workbook
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT),
    str(ROOT / "core"),
    str(ROOT / "modules/reports/daily_pdf_parser"),
]

from gd_pdf_tool import image_labels
from toolbox import review_classification
from toolbox.tasks.maintenance import maintain as python_maintain
from toolbox.wps_recovery import recovery_view as python_recovery_view
from toolbox.wps_recovery import save_pending, targets_for
from toolbox.runtime import ToolPaths
from shared.native.excel import excel_session
from shared.wps.config import normalize_runtime_config

TOOLBOX_TEST_TAGS = ()


def _cjk_font_path() -> Path | None:
    win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    for name in ("msyh.ttc", "simhei.ttf", "simsun.ttc", "msyhbd.ttc"):
        candidate = win_fonts / name
        if candidate.is_file():
            return candidate
    return None


def _render_chinese_labels_png(path: Path, font_path: Path) -> None:
    img = Image.new("RGB", (900, 360), "white")
    draw = ImageDraw.Draw(img)
    font = ImageFont.truetype(str(font_path), 36)
    draw.text((40, 40), "报价区间与容量统计表", fill="black", font=font)
    draw.text((40, 140), "燃煤机组", fill="black", font=font)
    draw.text((340, 140), "燃气机组", fill="black", font=font)
    draw.text((640, 140), "新能源机组", fill="black", font=font)
    draw.text((40, 240), "123.45% 678.90%", fill="black", font=font)
    img.save(path)


class _RustServiceSession:
    def __init__(self, workspace: Path, *, python_bin: str):
        binary = ROOT / "core/bin/toolbox-service.exe"
        self.proc = subprocess.Popen(
            [
                str(binary),
                "--workspace",
                str(workspace),
                "--code-root",
                str(ROOT),
                "--python",
                python_bin,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env={**os.environ, "TOOLBOX_DATA_ROOT": str(workspace)},
        )
        ready = json.loads(self.proc.stdout.readline())
        assert ready.get("event", {}).get("kind") == "service-ready", ready
        self._id = 0

    def call(self, method: str, params: dict | None = None):
        self._id += 1
        req = {"id": self._id, "method": method, "params": params or {}}
        self.proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()
        raw = self.proc.stdout.readline()
        assert raw, "toolbox-service exited unexpectedly"
        reply = json.loads(raw)
        if "error" in reply:
            raise ValueError(reply["error"])
        return reply["result"]

    def close(self):
        try:
            self.call("shutdown", {"cancel": True})
        except Exception:
            pass
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)


class Round22NativeMigrationsTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "WinRT OCR is Windows-only")
    def test_winrt_ocr_matches_powershell_and_handles_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.png"
            with patch.dict(os.environ, {"TOOLBOX_DOMAIN_BACKEND": "rust"}):
                with self.assertRaisesRegex(RuntimeError, "图片标签识别失败"):
                    image_labels.recognize_image_labels(missing)

            font_path = _cjk_font_path()
            if font_path is None:
                self.skipTest("No Windows CJK font found for OCR fixture")
            png = Path(tmp) / "labels.png"
            _render_chinese_labels_png(png, font_path)
            try:
                with patch.dict(os.environ, {"TOOLBOX_DOMAIN_BACKEND": "python"}):
                    ps_labels = image_labels.recognize_image_labels(png)
            except RuntimeError as exc:
                if "Simplified Chinese OCR" in str(exc):
                    self.skipTest("Windows Simplified Chinese OCR language feature not installed")
                raise
            with patch.dict(os.environ, {"TOOLBOX_DOMAIN_BACKEND": "rust"}), excel_session():
                rust_labels = image_labels.recognize_image_labels(png)
                rust_labels_warm = image_labels.recognize_image_labels(png)
            self.assertGreaterEqual(len(ps_labels), 2)
            self.assertEqual(rust_labels, rust_labels_warm)
            self.assertEqual(
                [item["text"] for item in rust_labels],
                [item["text"] for item in ps_labels],
            )
            for got, want in zip(rust_labels, ps_labels):
                for key in ("x", "y"):
                    self.assertAlmostEqual(
                        got["box"]["origin"][key], want["box"]["origin"][key], places=6
                    )
                for key in ("width", "height"):
                    self.assertAlmostEqual(
                        got["box"]["size"][key], want["box"]["size"][key], places=6
                    )

    @unittest.skipUnless(os.name == "nt", "toolbox-service.exe is Windows binary")
    def test_rust_service_maintenance_wps_recovery_and_updates_page_without_python(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rust_ws = Path(tmp) / "rust-ws"
            py_ws = Path(tmp) / "py-ws"
            rust_ws.mkdir()
            py_ws.mkdir()

            def seed(ws: Path) -> None:
                runs = ws / "logs/runs"
                runs.mkdir(parents=True)
                tb = ws / ".toolbox"
                tb.mkdir(parents=True)
                db_path = tb / "task_history.sqlite3"
                now = datetime.now()
                old_log = runs / "20200101_120000_deadbeef.log"
                old_log.write_text("old-log", encoding="utf-8")
                old_ts = (now - timedelta(days=200)).timestamp()
                os.utime(old_log, (old_ts, old_ts))
                recent_log = runs / "20261229_120000_1234abcd.log"
                recent_log.write_text("recent-log", encoding="utf-8")

                with closing(sqlite3.connect(db_path)) as db, db:
                    db.executescript(
                        """
                        CREATE TABLE tasks (
                            task_id TEXT PRIMARY KEY, state TEXT NOT NULL, owner_pid INTEGER,
                            finished_at TEXT, pending_verification INTEGER NOT NULL,
                            metadata TEXT NOT NULL, request_key TEXT UNIQUE, request_digest TEXT
                        );
                        PRAGMA user_version=1;
                        """
                    )
                    rows = [
                        (
                            "expired-1",
                            "succeeded",
                            None,
                            (now - timedelta(days=200)).isoformat(),
                            0,
                            json.dumps(
                                {
                                    "name": "旧任务",
                                    "log_path": str(old_log),
                                    "outputs": [],
                                }
                            ),
                        ),
                        (
                            "recent-fail",
                            "failed",
                            None,
                            (now - timedelta(days=2)).isoformat(),
                            0,
                            json.dumps(
                                {
                                    "name": "近期失败",
                                    "log_path": str(recent_log),
                                    "error_detail": {"code": "network"},
                                }
                            ),
                        ),
                        (
                            "pending-1",
                            "failed",
                            None,
                            (now - timedelta(days=1)).isoformat(),
                            1,
                            json.dumps({"name": "待核对"}),
                        ),
                    ]
                    db.executemany(
                        "INSERT INTO tasks VALUES (?,?,?,?,?,?,NULL,NULL)", rows
                    )

            seed(rust_ws)
            seed(py_ws)

            # Use a deliberately invalid python path so any fallback to service_compat.py fails loudly.
            svc = _RustServiceSession(
                rust_ws, python_bin=str(Path(tmp) / "no-python-allowed.exe")
            )
            try:
                # 1) tasks.maintenance: status, invalid save, valid save, clean, export
                rust_status = svc.call("tasks.maintenance", {"action": "status"})
                py_status = python_maintain(py_ws, {"action": "status"}, backend="rust")
                py_status.pop("removed", None)
                self.assertEqual(rust_status, py_status)

                with self.assertRaisesRegex(ValueError, "覆盖"):
                    svc.call(
                        "tasks.maintenance",
                        {
                            "action": "save",
                            "policy": {
                                "history_days": 5,
                                "success_log_days": 7,
                                "failure_log_days": 30,
                                "upload_days": 365,
                            },
                        },
                    )
                new_policy = {
                    "history_days": 90,
                    "success_log_days": 7,
                    "failure_log_days": 30,
                    "upload_days": 180,
                }
                self.assertEqual(
                    svc.call("tasks.maintenance", {"action": "save", "policy": new_policy})["policy"],
                    new_policy,
                )
                python_maintain(py_ws, {"action": "save", "policy": new_policy}, backend="rust")

                rust_clean = svc.call("tasks.maintenance", {"action": "clean"})
                py_clean = python_maintain(py_ws, {"action": "clean"}, backend="rust")
                py_clean.pop("removed", None)
                self.assertEqual(rust_clean["counts"], py_clean["counts"])
                self.assertEqual(rust_clean["failure_categories"], py_clean["failure_categories"])
                self.assertEqual(rust_clean["cleaned"], True)
                self.assertEqual(rust_clean["last_cleanup"]["history"], 1)
                self.assertEqual(rust_clean["last_cleanup"]["logs"], 1)
                self.assertEqual(rust_clean["last_cleanup"]["skipped"], 0)
                self.assertFalse((rust_ws / "logs/runs/20200101_120000_deadbeef.log").exists())

                rust_export = svc.call("tasks.maintenance", {"action": "export"})
                exported = json.loads(Path(rust_export["path"]).read_text(encoding="utf-8"))
                self.assertEqual(exported["schema"], 1)
                self.assertEqual(exported["backend"], "rust")
                self.assertEqual(exported["counts"], rust_clean["counts"])
                self.assertEqual(exported["failure_categories"], {"network": 1})

                # 2) wps.recovery: absent -> None; present with Chinese config -> exact digest match
                raw_config = {
                    "configs": [
                        {
                            "name": "华能配置 1",
                            "local_file": r"C:\data\日报.xlsx",
                            "source_type": "excel",
                            "source_url": "",
                            "kdocs_url": "https://www.kdocs.cn/l/abc123",
                            "regions": [
                                {
                                    "source_sheet": "日报",
                                    "source_start": "A1",
                                    "source_end": "C10",
                                    "target_sheet": "目标表",
                                    "target_start": "B2",
                                    "target_end": "D11",
                                }
                            ],
                        }
                    ]
                }
                self.assertIsNone(svc.call("wps.recovery", {"config": raw_config}))
                normalized = normalize_runtime_config(raw_config)
                targets = list(targets_for(normalized, [0]).values())
                with patch.dict(os.environ, {"TOOLBOX_DATA_ROOT": str(rust_ws)}):
                    save_pending(ToolPaths(rust_ws), {"targets": targets})
                    expected_view = python_recovery_view(ToolPaths(rust_ws), raw_config)
                rust_view = svc.call("wps.recovery", {"config": raw_config})
                self.assertEqual(rust_view, expected_view)
                self.assertEqual(rust_view["targets"][0]["indexes"], [0])

                # 3) ui.updates.page: rejects non-release URL natively without spawning Python
                with self.assertRaisesRegex(ValueError, "发布页面地址无效"):
                    svc.call("ui.updates.page", {"url": "https://example.com/evil"})
            finally:
                svc.close()

    def test_review_classification_rust_python_parity_and_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            template = root / "模板"
            template.mkdir()
            for station in review_classification.STATION_ALIASES:
                (template / station).mkdir()

            source = root / "12-29"
            source.mkdir()
            samples = [
                ("1,2号机日前交易结果查询(2026-12-29).xlsx", ["海门#1机组", "海门#2机组"]),
                ("实时交易结果查询(2026-12-29).xlsx", ["华归光伏电站"]),
                ("日前交易结果查询(2026-12-29) (1).xlsx", ["谢岗#1机组"]),
                ("日前交易结果查询(2026-12-29) (2).xlsx", ["华能（汕头金平）新能源"]),
                ("日前交易结果查询(2026-12-29) (3).xlsx", ["广澳海风场"]),
                ("日前交易结果查询(2026-12-29) (4).xlsx", ["汕头#1机组"]),
            ]
            for filename, sheets in samples:
                wb = Workbook()
                wb.remove(wb.active)
                for title in sheets:
                    ws = wb.create_sheet(title)
                    ws.append(["时刻", "电量", "结算电价"])
                    ws.append(["00:00", 12.5, 300.0])
                wb.save(source / filename)
                wb.close()

            with patch.dict(os.environ, {"TOOLBOX_DOMAIN_BACKEND": "python"}):
                py_plan = review_classification.plan_review_folder(
                    source, logger=lambda _: None, template=template
                )
            with patch.dict(os.environ, {"TOOLBOX_DOMAIN_BACKEND": "rust"}):
                rust_plan = review_classification.plan_review_folder(
                    source, logger=lambda _: None, template=template
                )
            self.assertEqual(rust_plan, py_plan)
            self.assertEqual(len(rust_plan.files), 6)

            # Verify auto mode (both cold fast-ZIP and warm native session) avoids openpyxl.
            with patch.dict(os.environ, {"TOOLBOX_DOMAIN_BACKEND": "auto"}), patch(
                "openpyxl.load_workbook", side_effect=AssertionError("should not use openpyxl")
            ):
                auto_plan = review_classification.plan_review_folder(
                    source, logger=lambda _: None, template=template
                )
                with excel_session():
                    # Warm up native session and verify identify_station routes through Rust sheet_paths.
                    self.assertEqual(
                        review_classification.identify_station(source / samples[0][0]),
                        "海门",
                    )
                    warm_plan = review_classification.plan_review_folder(
                        source, logger=lambda _: None, template=template
                    )
            self.assertEqual(auto_plan, py_plan)
            self.assertEqual(warm_plan, py_plan)


if __name__ == "__main__":
    unittest.main()
