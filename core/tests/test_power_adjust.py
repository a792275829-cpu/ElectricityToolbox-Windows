"""End-to-end tests for Power Adjust Assistant (功率调整助手)."""
from __future__ import annotations

import datetime as dt
import importlib.util
import inspect
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from openpyxl import Workbook, load_workbook

TOOLBOX_TEST_TAGS = ()
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "core") not in sys.path:
    sys.path.insert(0, str(ROOT / "core"))


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _rk_encode(v: float) -> bytes:
    iv = int(round(v))
    if abs(v - iv) < 1e-9:
        return struct.pack("<I", ((iv << 2) | 2) & 0xFFFFFFFF)
    cents = int(round(v * 100))
    return struct.pack("<I", ((cents << 2) | 3) & 0xFFFFFFFF)


def _make_decl_xls(path: Path) -> None:
    """Create a minimal valid BIFF8 `.xls` declaration workbook parseable by calamine & xls_patch."""
    wb = bytearray()

    def rec(op: int, body: bytes) -> None:
        wb.extend(struct.pack("<HH", op, len(body)))
        wb.extend(body)

    strings: list[str] = []
    for h in range(24):
        for m in (0, 15, 30, 45):
            strings.append(f"{h:02d}:{m:02d}")
    strings.append("调整系数")

    rec(0x0809, struct.pack("<HHHH", 0x0600, 0x0005, 0, 0))
    bs_name = b"Sheet1"
    bs_body_pos = len(wb) + 4
    rec(0x0085, struct.pack("<IHBB", 0, 0, len(bs_name), 0) + bs_name)

    sst = bytearray(struct.pack("<II", len(strings), len(strings)))
    for s in strings:
        raw = s.encode("utf-16-le")
        sst.extend(struct.pack("<HB", len(s), 1))
        sst.extend(raw)
    rec(0x00FC, bytes(sst))
    rec(0x000A, b"")

    sheet_offset = len(wb)
    struct.pack_into("<I", wb, bs_body_pos, sheet_offset)

    rec(0x0809, struct.pack("<HHHH", 0x0600, 0x0010, 0, 0))
    rec(0x027E, struct.pack("<HHH", 0, 0, 0) + _rk_encode(46331.0))
    rec(0x00FD, struct.pack("<HHHI", 0, 9, 0, len(strings) - 1))

    for idx in range(96):
        rec(0x00FD, struct.pack("<HHHI", idx + 1, 1, 0, idx))
        rec(0x0203, struct.pack("<HHHd", idx + 1, 2, 0, 10.0))

    for h in range(24):
        rec(0x00FD, struct.pack("<HHHI", h + 1, 8, 0, h * 4))
        rec(0x0203, struct.pack("<HHHd", h + 1, 9, 0, 1.0))

    for f_idx in range(3):
        rec(0x0006, struct.pack("<HHH", f_idx + 1, 5, 0) + b"\x00" * 16)

    rec(0x000A, b"")

    ssz = 512
    n_wb_secs = max((len(wb) + ssz - 1) // ssz, 8)
    wb_padded = bytes(wb) + b"\x00" * (n_wb_secs * ssz - len(wb))

    header = bytearray(ssz)
    header[0:8] = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    struct.pack_into("<H", header, 24, 0x003E)
    struct.pack_into("<H", header, 26, 0x0003)
    struct.pack_into("<H", header, 28, 0xFFFE)
    struct.pack_into("<H", header, 30, 9)
    struct.pack_into("<H", header, 32, 6)
    struct.pack_into("<I", header, 44, 1)
    struct.pack_into("<I", header, 48, 1)
    struct.pack_into("<I", header, 56, 4096)
    struct.pack_into("<I", header, 60, 0xFFFFFFFE)
    struct.pack_into("<I", header, 68, 0xFFFFFFFE)
    struct.pack_into("<I", header, 72, 0)
    for i in range(109):
        struct.pack_into("<I", header, 76 + i * 4, 0 if i == 0 else 0xFFFFFFFF)

    fat = bytearray(b"\xff" * ssz)
    struct.pack_into("<I", fat, 0, 0xFFFFFFFD)
    struct.pack_into("<I", fat, 4, 0xFFFFFFFE)
    for i in range(n_wb_secs):
        sec_id = 2 + i
        nxt = (sec_id + 1) if (i + 1 < n_wb_secs) else 0xFFFFFFFE
        struct.pack_into("<I", fat, sec_id * 4, nxt)

    directory = bytearray(ssz)
    root_name = "Root Entry\0".encode("utf-16-le")
    directory[0 : len(root_name)] = root_name
    struct.pack_into("<H", directory, 64, len(root_name))
    directory[66] = 5

    e = 128
    wb_name = "Workbook\0".encode("utf-16-le")
    directory[e : e + len(wb_name)] = wb_name
    struct.pack_into("<H", directory, e + 64, len(wb_name))
    directory[e + 66] = 2
    struct.pack_into("<I", directory, e + 116, 2)
    struct.pack_into("<I", directory, e + 120, len(wb_padded))
    struct.pack_into("<III", directory, 68, 0xFFFFFFFF, 0xFFFFFFFF, 1)
    struct.pack_into("<III", directory, e + 68, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF)
    struct.pack_into("<I", directory, 116, 0xFFFFFFFE)

    path.write_bytes(bytes(header) + bytes(fat) + bytes(directory) + wb_padded)


def _make_clearing_xlsx(path: Path, station: str, rows: list[tuple[str, str, list[float]]]) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = station
    ws.append(["日期", "数据类型", *[f"{h:02d}:00" for h in range(24)]])
    for day, typ, vals in rows:
        ws.append([day, typ, *vals])
    wb.save(path)


def _make_price_xlsx(
    path: Path,
    da_rows: list[tuple[str, list[float]]],
    rt_rows: list[tuple[str, list[float]]],
) -> None:
    wb = Workbook()
    ws_da = wb.active
    ws_da.title = "日前价格"
    ws_da.append(["日期", *[f"{h}时" for h in range(24)]])
    for day, vals in da_rows:
        ws_da.append([day, *vals])
    ws_rt = wb.create_sheet("实时价格")
    ws_rt.append(["日期", *[f"{h}时" for h in range(24)]])
    for day, vals in rt_rows:
        ws_rt.append([day, *vals])
    wb.save(path)


def _make_rev_template(path: Path, *, haifeng: bool = False, with_data: bool = False) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "8月份" if haifeng else "8月"
    if haifeng:
        ws.cell(2, 13, "日前\n电价")
        ws.cell(4, 4, "=C4*0.965")
        ws.cell(4, 9, "=IF(F4-D4>0,MAX(F4-D4-0.4*MAX(F4,0.2*594),0),0)")
        ws.cell(4, 1, dt.datetime(2026, 8, 1))
        summary = wb.create_sheet("合计")
        summary.cell(1, 1, "月份")
        summary.cell(2, 1, "8月份")
        summary.cell(2, 2, "='8月份'!Y3")
    else:
        ws.cell(2, 13, "上网\n电量")
        ws.cell(4, 4, "=C4*0.982")
        ws.cell(4, 9, "=IF(F4-D4>0,MAX(F4-D4-0.4*MAX(F4,0.2*88),0),0)")
        ws.cell(4, 1, dt.datetime(2026, 8, 1))
    if with_data:
        for h in range(24):
            r = 4 + h
            ws.cell(r, 2, f"{h}:00")
            if haifeng:
                ws.cell(r, 3, 100.0)
                ws.cell(r, 12, 95.0)
                ws.cell(r, 13, 300.0)
                ws.cell(r, 14, 105.0)
                ws.cell(r, 15, 360.0)
                ws.cell(r, 18, 102.0)
            else:
                ws.cell(r, 3, 50.0)
                ws.cell(r, 10, 55.0)
                ws.cell(r, 11, 52.0)
                ws.cell(r, 12, 280.0)
                ws.cell(r, 13, 60.0)
                ws.cell(r, 14, 340.0)
    wb.save(path)


class _RustServiceClient:
    def __init__(self, data_root: Path):
        exe = Path(os.environ.get("TOOLBOX_SOURCE_SERVICE") or ROOT / "core/bin/toolbox-service.exe")
        if not exe.is_file():
            raise unittest.SkipTest("toolbox-service.exe not built yet")
        env = os.environ.copy()
        env["TOOLBOX_DATA_ROOT"] = str(data_root)
        env["PYTHONUTF8"] = "1"
        self.proc = subprocess.Popen(
            [str(exe), "--workspace", str(ROOT), "--python", sys.executable],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            cwd=str(ROOT),
            env=env,
        )
        ready = self.proc.stdout.readline()
        assert "service-ready" in ready, f"unexpected startup line: {ready}"
        self._seq = 0

    def call(self, method: str, params: dict | None = None):
        self._seq += 1
        req = json.dumps({"id": self._seq, "method": method, "params": params or {}}, ensure_ascii=False)
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.proc.stdin.write(req + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        assert line, "service closed unexpectedly"
        reply = json.loads(line)
        if "error" in reply and reply["error"]:
            raise RuntimeError(reply["error"])
        return reply["result"]

    def close(self) -> None:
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
        self.proc.wait(timeout=5)


class PowerAdjustEndToEndTests(unittest.TestCase):
    def test_edited_fetch_workbook_drives_recommendations(self) -> None:
        mod = _load_module("pa_edit_book", ROOT / "modules/analysis/power_adjust/fetch_power_adjust.py")
        base = self.data_root / "modules/analysis/power_adjust"
        folder = base / "uploads"
        folder.mkdir(parents=True)
        imports = []
        payload = {"revenue": {"2026-10-01": {"0": {"r": 10, "s": 20}, "1": {"r": 10}}}}
        path = mod._store_station(folder, imports, "归湖", payload, "2026-10-02 00:00")
        (base / "config.json").write_text(json.dumps({"imports": imports}), encoding="utf-8")
        self.svc.call("power_adjust.reload")
        rec = self.svc.call("power_adjust.recommend", {"company": "归湖"})
        self.assertEqual([r["n"] for r in rec["recs"]][:2], [1, 0])
        wb = load_workbook(path)
        wb["归湖"]["D3"] = 0
        wb.save(path)
        self.svc.call("power_adjust.reload")
        rec = self.svc.call("power_adjust.recommend", {"company": "归湖"})
        self.assertEqual([r["n"] for r in rec["recs"]][:2], [1, 1])
        wb["归湖"]["B3"] = 0
        wb.save(path)
        wb.close()
        state = self.svc.call("power_adjust.reload")
        self.assertIn("重复", state["_sheet_errors"]["归湖"])
        original = path.read_bytes()
        with self.assertRaisesRegex(ValueError, "重复"):
            mod._store_station(folder, imports, "归湖", payload, "later")
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(list(folder.glob("*.xlsx")), [path])

    def test_sample_days_skip_dates_without_a_valid_pair(self) -> None:
        base = self.data_root / "modules/analysis/power_adjust"
        (base / "uploads").mkdir(parents=True, exist_ok=True)
        rel = "uploads/fetchdata_归湖_sample.json"
        payload = {"company": "归湖", "revenue": {
            "2026-10-01": {str(h): {"r": 10, "s": 20} for h in range(24)},
            "2026-10-02": {str(h): {"r": 10, "s": None} for h in range(24)},
            "2026-10-03": {"0": {"r": 10, "s": 20}},
        }}
        (base / rel).write_text(json.dumps(payload), encoding="utf-8")
        (base / "config.json").write_text(json.dumps({"imports": [
            {"company": "归湖", "type": "fetch_data", "path": rel, "added": "2026-10-04 00:00"}
        ]}), encoding="utf-8")
        self.svc.call("power_adjust.reload")
        rec = self.svc.call("power_adjust.recommend", {"company": "归湖", "end": "2026-10-02"})
        self.assertEqual(rec["sample_days"], 1)
        self.assertEqual([r["n"] for r in rec["recs"]], [1] * 24)
        rec = self.svc.call("power_adjust.recommend", {"company": "归湖", "end": "2026-10-03"})
        self.assertEqual(rec["sample_days"], 2)
        self.assertEqual([r["n"] for r in rec["recs"]], [2] + [1] * 23)

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.data_root = self.base / "data"
        self.data_root.mkdir()
        self.svc = _RustServiceClient(self.data_root)

    def tearDown(self) -> None:
        self.svc.close()
        self.tmp.cleanup()

    def _seed_online(self, *days: str, missing_hour: int | None = None) -> None:
        base = self.data_root / "modules/analysis/power_adjust"
        base.mkdir(parents=True, exist_ok=True)
        data = {"company": "鮀莲", "revenue": {
            day: {str(h): {"r": 100, "s": None if h == missing_hour else 150}
                  for h in range(24)} for day in days
        }}
        name = "fetchdata_鮀莲.json"
        (base / name).write_text(json.dumps(data), encoding="utf-8")
        (base / "config.json").write_text(json.dumps({"imports": [
            {"company": "鮀莲", "type": "fetch_data", "path": name, "added": "2026-10-04 00:00"}
        ]}), encoding="utf-8")
        self.svc.call("power_adjust.reload")

    def test_shared_decl_station_names_and_night_rules(self) -> None:
        stations = ("归湖", "鮀莲", "海风")
        base = self.data_root / "modules/analysis/power_adjust"
        base.mkdir(parents=True, exist_ok=True)
        imports = []
        for station in stations:
            data = {"company": station, "revenue": {"2026-10-01": {
                str(h): {"r": 100, "s": 150} for h in range(24)
            }}}
            name = f"fetchdata_{station}.json"
            (base / name).write_text(json.dumps(data), encoding="utf-8")
            imports.append({"company": station, "type": "fetch_data", "path": name, "added": "2026-10-01 00:00"})
        (base / "config.json").write_text(json.dumps({"imports": imports}), encoding="utf-8")
        call = self.svc.call
        call("power_adjust.reload")
        src = self.base / "2026.12.31海风短期功率调整.xlsx"
        wb = Workbook()
        ws = wb.active
        ws.title = "海风测试"
        ws["T1"] = "海风系数调整"
        ws["M1"] = "调整系数"
        ws["A1"] = dt.date(2026, 12, 31)
        for i in range(96):
            ws.cell(i + 2, 2, f"{i // 4:02}:{i % 4 * 15:02}")
        for h in range(24):
            ws.cell(h + 2, 12, f"{h:02}:00")
            ws.cell(h + 2, 13, 1).number_format = "0.00"
            ws.cell(h + 2, 10, f"=M{h + 2}*2")
        wb.save(src)
        wb.close()
        call("power_adjust.import", {"path": str(src), "ftype": "decl", "company": "海风"})
        state = call("power_adjust.reload")
        self.assertEqual(set(state["_decl_files"]), set(stations))
        self.assertEqual(len({v[0] for v in state["_decl_files"].values()}), 1)
        for station in stations:
            rec = call("power_adjust.recommend", {"company": station})
            self.assertTrue(rec["suggested_name"].endswith(station + "短期功率调整.xlsx"))
            dest = self.base / f"2027.1.2{station}短期功率调整.xlsx"
            result = call("power_adjust.export_decl", {
                "company": station, "save_path": str(dest), "overrides": {"8": 1.15},
                "pv_night_fixed_one": True,
            })
            self.assertTrue(result["verified"])
            out = load_workbook(dest)
            try:
                sheet = out.active
                self.assertTrue(sheet.title.startswith(station))
                self.assertEqual(sheet["T1"].value, station + "系数调整")
                self.assertEqual(sheet["A1"].value.date(), dt.date(2027, 1, 2))
                self.assertEqual(sheet["M10"].value, 1.15)
                self.assertEqual(sheet["M2"].value, sheet["M12"].value if station == "海风" else 1)
                self.assertNotEqual(sheet["M12"].value, 1)
                self.assertEqual(sheet["J10"].value, "=M10*2")
            finally:
                out.close()

    def test_decl_missing_day_requires_confirmation_even_with_24_coefficients(self) -> None:
        call = self.svc.call
        self._seed_online("2026-10-01", "2026-10-03")
        tpl = self.base / "2026.11.4鮀莲短期功率调整.xls"
        _make_decl_xls(tpl)
        call("power_adjust.import", {"path": str(tpl), "ftype": "decl", "link_company": "鮀莲"})
        out = self.base / "2026.11.6鮀莲短期功率调整.xls"
        args = dict(company="鮀莲", start="2026-10-01", end="2026-10-03",
                    pv_night_fixed_one=False, save_path=str(out))
        method = "power_adjust.export_decl"
        warning = call(method, args)["confirmation_required"]
        self.assertIn("完整 2/3 天", warning)
        self.assertIn("2026-10-02 全天", warning)
        self.assertFalse(out.exists())
        result = call(method, dict(args, confirmed_gaps=warning))
        self.assertTrue(result["verified"])
        self.assertEqual(result["formula_count"], 3)
        contents = out.read_bytes()
        recs = call("power_adjust.recommend", args)["recs"]
        self.assertEqual(len(recs), 24)
        for h, rec in enumerate(recs):
            self.assertEqual(rec["n"], 2)
            self.assertIn(struct.pack("<HHHHHd", 0x203, 14, h + 1, 9, 0, rec["coef"]), contents)
        self.assertIn("confirmation_required", call(method, args))

    def test_decl_requires_all_hours_and_confirmation_for_partial_history(self) -> None:
        day = "2026-10-01"
        call = self.svc.call
        self._seed_online(day, missing_hour=10)
        tpl = self.base / "2026.11.4鮀莲短期功率调整.xls"
        _make_decl_xls(tpl)
        call("power_adjust.import", {"path": str(tpl), "ftype": "decl", "link_company": "鮀莲"})
        out = self.base / "2026.11.6鮀莲短期功率调整.xls"
        out.write_bytes(b"unchanged")
        args = dict(company="鮀莲", start=day, end="2026-10-02", save_path=str(out))
        method = "power_adjust.export_decl"
        with self.assertRaisesRegex(RuntimeError, "10:00"):
            call(method, args)
        with self.assertRaisesRegex(RuntimeError, "日期"):
            call(method, dict(args, start="invalid"))
        with self.assertRaisesRegex(RuntimeError, "日期"):
            call(method, dict(args, start="2026-10-03"))
        self.assertEqual(call("power_adjust.state")["_price_range"]["鮀莲"]["days"], 0)
        args["overrides"] = {"10": 1.17}
        warning = call(method, args)["confirmation_required"]
        self.assertIn("2026-10-01 缺 10 时", warning)
        self.assertIn("2026-10-02 全天", warning)
        self.assertIn("完整 0/2 天", warning)
        args["confirmed_gaps"] = warning
        self.assertIn("confirmation_required", call(method, dict(args, end=day)))
        self.assertEqual(out.read_bytes(), b"unchanged")
        self.assertTrue(call(method, args)["verified"])
        self.assertIn(struct.pack("<HHHHHd", 0x203, 14, 11, 9, 0, 1.17), out.read_bytes())

    def test_online_only_workflow_overrides_and_exports(self) -> None:
        # 1. Default state & params baseline
        st = self.svc.call("power_adjust.state")
        self.assertEqual(st["sensitivity"], 1.0)
        self.assertEqual(st["coef_min"], 0.6)
        self.assertEqual(st["coef_max"], 1.4)
        self.assertEqual(len(st["prob_tiers"]["high"]), 5)
        self.assertEqual(st["fetch"]["stations"], ["归湖", "鮀莲", "海风"])

        # 2. Save params strips any obsolete credentials/units/company_map
        self.svc.call(
            "power_adjust.save_params",
            {
                "sensitivity": 1.0,
                "coef_min": 0.6,
                "coef_max": 1.4,
                "fetch": {
                    "enabled": True,
                    "username": "secret-user",
                    "password": "secret-password",
                    "stations": ["归湖", "鮀莲", "海风"],
                },
            },
        )
        raw_cfg = json.loads((self.data_root / "modules/analysis/power_adjust/config.json").read_text(encoding="utf-8"))
        self.assertNotIn("username", raw_cfg["fetch"])
        self.assertNotIn("password", raw_cfg["fetch"])
        self.assertNotIn("units", raw_cfg["fetch"])
        self.assertNotIn("company_map", raw_cfg["fetch"])

        # Legacy local files cannot supply missing days.
        clearing_xlsx = self.base / "出清结果.xlsx"
        _make_clearing_xlsx(
            clearing_xlsx,
            "鮀莲光伏电站",
            [
                ("2026-10-01", "日前出清电价", [100.0] * 24),
                ("2026-10-01", "实时出清电价", [150.0] * 24),
                ("2026-10-02", "日前出清电价", [100.0] * 24),
                ("2026-10-02", "实时出清电价", [150.0] * 24),
            ],
        )
        price_xlsx = self.base / "2026年现货价格分析-鮀莲.xlsx"
        _make_price_xlsx(
            price_xlsx,
            [("2026-10-01", [100.0] * 24), ("2026-10-03", [100.0] * 24)],
            [("2026-10-01", [50.0] * 24), ("2026-10-03", [50.0] * 24)],
        )

        uploads = self.data_root / "modules/analysis/power_adjust/uploads"
        uploads.mkdir(parents=True, exist_ok=True)
        fetch_json = uploads / "fetchdata_鮀莲_2026-10-02_2026-10-02.json"
        fetch_json.write_text(
            json.dumps(
                {
                    "company": "鮀莲",
                    "revenue": {
                        "2026-10-02": {
                            str(h): {"g": 5.0, "r": 100.0, "s": 80.0, "af": 52.0, "ag": 50.0}
                            for h in range(24)
                        }
                    },
                    "output": {"2026-10-02": {str(h): 55.0 for h in range(24)}},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        cfg_file = self.data_root / "modules/analysis/power_adjust/config.json"
        cfg_data = json.loads(cfg_file.read_text(encoding="utf-8"))
        cfg_data["imports"].append(
            {
                "company": "鮀莲光伏电站",
                "type": "fetch_data",
                "path": f"uploads/{fetch_json.name}",
                "added": "2026-10-02 12:00",
            }
        )
        cfg_data["imports"].extend([
            {"company": "鮀莲", "type": "price", "src": src, "path": str(path), "added": "2026-10-03 00:00"}
            for src, path in (("clearing", clearing_xlsx), ("analysis", price_xlsx))
        ])
        cfg_file.write_text(json.dumps(cfg_data), encoding="utf-8")
        self.svc.call("power_adjust.reload")
        rec = self.svc.call("power_adjust.recommend", {"company": "鮀莲光伏电站"})
        self.assertEqual(rec["company"], "鮀莲")
        self.assertEqual(rec["src"], "在线抓取")
        self.assertEqual(rec["sample_days"], 1)
        h0 = rec["recs"][0]
        self.assertEqual(h0["n"], 1)
        self.assertEqual(h0["n_pos"], 0)
        self.assertEqual(h0["n_neg"], 1)

        # 4. Analysis & recommendation exports (including overrides)
        ana_out = self.base / "out_analysis.xlsx"
        rec_out = self.base / "out_rec.xlsx"
        self.svc.call("power_adjust.export_analysis", {"company": "鮀莲", "save_path": str(ana_out)})
        exp_rec = self.svc.call(
            "power_adjust.export_rec",
            {
                "company": "鮀莲",
                "save_path": str(rec_out),
                "overrides": {"10": 1.18},
            },
        )
        self.assertEqual(exp_rec["override_count"], 1)
        wb_ana = load_workbook(ana_out)
        self.assertEqual(wb_ana.active.max_row, 25)
        wb_ana.close()
        wb_rec = load_workbook(rec_out)
        self.assertEqual(wb_rec.active.max_row, 25)
        self.assertEqual(wb_rec.active.cell(12, 9).value, 1.18)
        self.assertEqual(wb_rec.active.cell(12, 10).value, "人工微调")
        wb_rec.close()

        # 5. Declaration BIFF8 `.xls` in-place patch with overrides & readback verification
        decl_tpl = self.base / "2026.11.4鮀莲短期功率调整.xls"
        _make_decl_xls(decl_tpl)
        self.svc.call(
            "power_adjust.import",
            {"path": str(decl_tpl), "ftype": "decl", "link_company": "鮀莲"},
        )
        decl_out = self.base / "2026.11.6鮀莲短期功率调整.xls"
        res_decl = self.svc.call(
            "power_adjust.export_decl",
            {
                "company": "鮀莲",
                "weather": "晴",
                "extra": 0.12,
                "pv_night_fixed_one": True,
                "overrides": {"8": 1.15, "12": 0.85},
                "save_path": str(decl_out),
            },
        )
        self.assertTrue(res_decl["verified"])
        self.assertEqual(res_decl["formula_count"], 3)
        self.assertEqual(res_decl["override_count"], 2)
        self.assertEqual(decl_out.stat().st_size, decl_tpl.stat().st_size)

        self.assertTrue(rec["suggested_name"].endswith(".xlsx"))
        src = decl_tpl.with_suffix(".xlsx")
        wb = Workbook()
        ws = wb.active
        ws["A1"] = dt.date(2026, 11, 4)
        ws["A1"].number_format = "yyyy-mm-dd"
        for i in range(96):
            ws.cell(i + 2, 2, f"{i // 4:02}:{i % 4 * 15:02}")
        for h in range(24):
            ws.cell(h + 2, 9, f"{h:02}:00")
            ws.cell(h + 2, 10, 1).number_format = "0.000"
            ws.cell(h + 2, 11, f"=J{h + 2}*2")
        wb.save(src)
        wb.close()
        original = src.read_bytes()
        self.svc.call("power_adjust.import", {"path": str(src), "ftype": "decl", "link_company": "鮀莲"})
        dest = decl_out.with_suffix(".xlsx")
        args = {"company": "鮀莲", "overrides": {"8": 1.15}, "save_path": str(dest)}
        result = self.svc.call("power_adjust.export_decl", args)
        self.assertTrue(result["verified"])
        self.assertEqual(result["formula_count"], 24)
        out = load_workbook(dest)
        try:
            self.assertEqual(out.active["A1"].value.date(), dt.date(2026, 11, 6))
            self.assertEqual(out.active["A1"].number_format, "yyyy-mm-dd")
            self.assertEqual(out.active["J10"].value, 1.15)
            self.assertEqual(out.active["J10"].number_format, "0.000")
            self.assertEqual(out.active["K10"].value, "=J10*2")
            self.assertIsNone(out.active["J26"].value)
        finally:
            out.close()
        bound = next(self.data_root.rglob("*" + src.name))
        with self.assertRaisesRegex(RuntimeError, "不能覆盖"):
            self.svc.call("power_adjust.export_decl", {**args, "save_path": str(bound)})
        self.assertEqual(bound.read_bytes(), original)
        self.assertEqual(src.read_bytes(), original)

    def test_only_declaration_template_import_allowed(self) -> None:
        template = self.base / "test.xlsx"
        _make_rev_template(template, haifeng=True, with_data=True)
        for kind in ("revtpl", "price", "output", "revenue", "clearing", "fetch_data"):
            with self.subTest(kind=kind), self.assertRaisesRegex(RuntimeError, "申报表模板"):
                self.svc.call("power_adjust.import", {"path": str(template), "ftype": kind})
        self.assertFalse((self.data_root / "modules/analysis/power_adjust/uploads").exists())

    def test_legacy_revenue_template_cannot_supply_prices(self) -> None:
        base = self.data_root / "modules/analysis/power_adjust"
        base.mkdir(parents=True, exist_ok=True)
        template = base / "海风博弈收益统计-新.xlsx"
        _make_rev_template(template, haifeng=True, with_data=True)
        (base / "config.json").write_text(json.dumps({"imports": [
            {"company": "海风", "type": "revtpl", "path": template.name, "added": "2026-10-03 00:00"}
        ]}), encoding="utf-8")
        self.svc.call("power_adjust.reload")
        state = self.svc.call("power_adjust.state")
        self.assertFalse(state["has_data"])
        self.assertEqual(state["imports"], [])
        self.assertTrue(template.exists())
        with self.assertRaisesRegex(RuntimeError, "清能"):
            self.svc.call("power_adjust.recommend", {"company": "海风"})


class PowerAdjustFetchAndContractTests(unittest.TestCase):
    def test_read_recovery_restores_company_and_retries_on_promoted_browser(self) -> None:
        from shared.auth.requests import AuthenticatedContext
        from shared.excel.read_context import launch_read_context

        playwright, auth, browser = Mock(), Mock(), Mock()
        auth.BASE_URL = "https://test.invalid"
        auth.playwright_proxy.return_value = None
        owned_browser = Mock()
        auth.launch_context.return_value = AuthenticatedContext(browser, auth, browser=owned_browser)
        api = playwright.request.new_context.return_value
        api.get.return_value = Mock(status=401)
        browser.request.get.side_effect = [Mock(status=200), Mock(status=200)]
        url = auth.BASE_URL + "/gdfire/api/data/net/load"

        def recover(context, *_credentials):
            context.new_page()
            return True

        auth.try_auto_login.side_effect = recover
        with tempfile.TemporaryDirectory() as directory:
            auth.AUTH_STATE_PATH = Path(directory) / "auth_state.json"
            state = {"cookies": [{"name": "test", "value": "mock"}], "origins": []}
            auth.AUTH_STATE_PATH.write_text(json.dumps(state), encoding="utf-8")
            api.storage_state.return_value = state
            with patch("shared.excel.read_context.prepare_browser_session", return_value=False):
                context = launch_read_context(playwright, auth, headless=True)
                auth.launch_context.assert_not_called()
            try:
                context._qingneng_credentials = ("test", "mock")
                context._qingneng_revision = "test"
                context._qingneng_tenant = "test-company"
                with patch("shared.auth.credentials.read_json", return_value={"revision": "test"}):
                    context.request.get(url, timeout=1000)
            finally:
                context.close()

        api.get.assert_called_once_with(url, timeout=1000)
        api.dispose.assert_called_once()
        browser.add_cookies.assert_called_once_with(state["cookies"])
        browser.close.assert_called_once()
        owned_browser.close.assert_called_once()
        self.assertEqual(browser.request.get.call_args_list, [
            call(auth.BASE_URL + "/usercenter/web/switchTenant", params={"tenantId": "test-company"}, timeout=20000),
            call(url, timeout=1000),
        ])

    def test_expired_parallel_session_replays_only_unfinished_reads(self) -> None:
        from contextlib import nullcontext

        mod = _load_module("pa_read_pool_test", ROOT / "modules/analysis/power_adjust/fetch_power_adjust.py")
        login_context, auth, playwright, handle, log = Mock(), Mock(), Mock(), Mock(), Mock()
        auth.BASE_URL = "https://test.invalid"
        fake_response = Mock(status=401)
        playwright.request.new_context.return_value.get.return_value = fake_response

        def read(index, context):
            if context is not login_context and index == 1:
                context.request.get(auth.BASE_URL + "/gdfire/api/data/spot/trade/unit")
            return (index, context is login_context)

        jobs = [mod._ReadJob("trade", str(i), "", lambda context, i=i: read(i, context))
                for i in range(5)]
        with patch("playwright.sync_api.sync_playwright", side_effect=lambda: nullcontext(playwright)):
            mod._station_reads(login_context, auth, jobs, handle, log, parallel=True)

        self.assertEqual([call.args[1] for call in handle.call_args_list],
                         [(0, False), (1, True), (2, False), (3, True), (4, True)])
        fake_response.dispose.assert_called_once()
        self.assertEqual(playwright.request.new_context.return_value.dispose.call_count, mod.READ_CONCURRENCY)
        log.assert_called_once()

    def test_sparse_fetch_writes_only_requested_date_blocks(self) -> None:
        mod = _load_module("pa_sparse_test", ROOT / "modules/analysis/power_adjust/fetch_power_adjust.py")
        first, last = "2026-10-01", "2026-10-05"
        selected = [first, last]
        days = mod._fetch_days(dt.date.fromisoformat(first), dt.date.fromisoformat(last), [last, first, last])
        self.assertEqual([(a.isoformat(), b.isoformat()) for a, b in mod._trade_windows(days)],
                         [(first, first), (last, last)])
        collector = Mock(return_value=(
            {"归湖": {"revenue": {first: {"0": {"r": 2}}}, "output": {}}},
            [],
            [],
        ))
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"TOOLBOX_DATA_ROOT": tmp}), patch.object(
            mod.CredentialStore, "load", return_value={"username": "sample-user", "password": "sample-password"},
        ):
            result = mod.run_fetch(ROOT, first, last, stations=["归湖"], fetch_dates=selected,
                                   collector=collector, log=Mock())
            self.assertEqual(collector.call_args.kwargs["fetch_dates"], selected)
            with open(result["outputs"][0], "rb") as stream:
                wb = load_workbook(stream, read_only=True)
                try:
                    sheet = wb["归湖"]
                    rows = list(sheet.iter_rows(min_row=2, values_only=True))
                    self.assertEqual([row[0].date().isoformat() for row in rows], [first] * 24 + [last] * 24)
                    self.assertEqual([row[1] for row in rows], list(range(24)) * 2)
                    self.assertEqual(rows[0][2], 2)
                    self.assertIsNone(rows[24][2])
                    self.assertEqual(sheet["A2"].number_format, "yyyy-mm-dd")
                    self.assertEqual(sheet["B2"].number_format, "00")
                finally:
                    wb.close()

    def test_company_timeout_retries_only_the_lookup(self) -> None:
        from playwright.sync_api import TimeoutError as RequestTimeout
        mod = _load_module("pa_retry_test", ROOT / "modules/analysis/power_adjust/fetch_power_adjust.py")
        auth, ctx, log = Mock(), object(), Mock()
        auth.get_companies.side_effect = [RequestTimeout("timeout"), [{"name": "test"}]]
        with patch.object(mod.time, "sleep") as delay:
            self.assertEqual(mod._get_companies_with_retry(auth, ctx, log), [{"name": "test"}])
            delay.assert_called_once_with(2)
            self.assertEqual(auth.get_companies.call_count, 2)
            auth.get_companies.reset_mock()
            auth.get_companies.side_effect = RequestTimeout("timeout")
            with self.assertRaisesRegex(RuntimeError, "连续 3 次超时") as error:
                mod._get_companies_with_retry(auth, ctx, log)
            self.assertTrue(error.exception.__suppress_context__)
            self.assertEqual(auth.get_companies.call_count, 3)
            auth.get_companies.reset_mock()
            auth.get_companies.side_effect = ValueError("invalid")
            with self.assertRaises(ValueError):
                mod._get_companies_with_retry(auth, ctx, log)
            auth.get_companies.assert_called_once_with(ctx)

    def test_fetch_reuses_qingneng_credentials_and_auto_discovery_without_override_params(self) -> None:
        fetch_mod = _load_module("pa_fetch_test", ROOT / "modules/analysis/power_adjust/fetch_power_adjust.py")

        # Verify obsolete parameters were completely removed
        sig = inspect.signature(fetch_mod.run_fetch)
        self.assertNotIn("override_username", sig.parameters)
        self.assertNotIn("override_password", sig.parameters)
        self.assertNotIn("insecure_tls", sig.parameters)
        self.assertIn("stations", sig.parameters)

        # Verify station discovery helpers match all three stations
        companies = [
            {"tenantId": "t1", "name": "潮州潮安光伏公司"},
            {"tenantId": "t2", "name": "汕头金平新能源公司"},
            {"tenantId": "t3", "name": "华能广东汕头海上风电有限责任公司"},
        ]
        self.assertEqual(fetch_mod.resolve_tenant(companies, fetch_mod.STATION_SPEC_MAP["归湖"])["tenantId"], "t1")
        self.assertEqual(fetch_mod.resolve_tenant(companies, fetch_mod.STATION_SPEC_MAP["鮀莲"])["tenantId"], "t2")
        self.assertEqual(fetch_mod.resolve_tenant(companies, fetch_mod.STATION_SPEC_MAP["海风"])["tenantId"], "t3")

        with tempfile.TemporaryDirectory() as tmp:
            data_root = Path(tmp) / "data"
            seen_calls = []

            def _fake_collector(workspace, start_d, end_d, selected, *, username, password, log):
                seen_calls.append((start_d.isoformat(), end_d.isoformat(), list(selected), username, password))
                fetched = {
                    st: {
                        "revenue": {
                            start_d.isoformat(): {
                                "0": {"g": 1.0, "r": 200.0, "s": 210.0, "af": 10.0, "ag": 10.0, "online": 10.0}
                            }
                        },
                        "output": {start_d.isoformat(): {"0": 10.0}},
                    }
                    for st in selected
                }
                return fetched, [{"station": st, "revenue_days": 1, "output_days": 1} for st in selected], []

            logs: list[str] = []
            with patch.dict(os.environ, {"TOOLBOX_DATA_ROOT": str(data_root)}), patch.object(
                fetch_mod.CredentialStore,
                "load",
                return_value={"username": "dpapi-user", "password": "dpapi-password"},
            ):
                res = fetch_mod.run_fetch(
                    ROOT,
                    "2026-08-01",
                    "2026-10-10",
                    stations=["归湖", "海风"],
                    log=logs.append,
                    collector=_fake_collector,
                )

            self.assertEqual(len(res["outputs"]), 2)
            self.assertEqual(
                seen_calls[-1],
                ("2026-08-01", "2026-10-10", ["归湖", "海风"], "dpapi-user", "dpapi-password"),
            )
            self.assertNotIn("dpapi-password", "\n".join(logs))
            saved_cfg = (data_root / "modules/analysis/power_adjust/config.json").read_text(encoding="utf-8")
            self.assertNotIn("dpapi-password", saved_cfg)
            self.assertNotIn("dpapi-user", saved_cfg)

    def test_station_fetch_merges_active_ranges_and_preserves_readings(self) -> None:
        mod = _load_module("pa_merge_test", ROOT / "modules/analysis/power_adjust/fetch_power_adjust.py")
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "uploads"
            folder.mkdir()
            other = [{"company": "海风", "type": "fetch_data"}, {"company": "归湖", "type": "price"}]
            imports = other.copy()
            day = "2026-10-01"
            for index, rec in enumerate([{"s": 1, "r": 2}, {"s": 3, "r": None}]):
                path = folder / f"fetchdata_归湖_{index}.json"
                old = {"company": "归湖", "revenue": {day: {"0": rec}}, "output": {day: {"1": 7}}}
                path.write_text(json.dumps(old), encoding="utf-8")
                imports.append({"company": "归湖", "type": "fetch_data", "path": f"uploads/{path.name}"})
            new = {"revenue": {day: {"0": {"r": None, "g": 0}}, "2026-10-02": {"1": {"r": 4}}}}
            dest = mod._store_station(folder, imports, "归湖", new, "now")
            self.assertEqual(dest.name, "fetchdata_归湖.xlsx")
            self.assertEqual(mod._store_station(folder, imports, "归湖", {"output": {day: {"0": 0}}}, "later"), dest)
            self.assertEqual(imports[:-1], other)
            self.assertEqual(imports[-1]["path"], "uploads/fetchdata_归湖.xlsx")
            wb = load_workbook(dest)
            sheet = wb["归湖"]
            self.assertEqual(sheet.max_row, 49)
            self.assertEqual(sheet["A2"].number_format, "yyyy-mm-dd")
            self.assertEqual(sheet["B2"].number_format, "00")
            self.assertEqual([sheet[c].value for c in ("C2", "D2", "E2", "H2", "H3", "C27")], [2, 3, 0, 0, 7, 4])
            sheet["C2"] = -5
            sheet["D3"] = 0
            wb.save(dest)
            wb.close()
            mod._store_station(folder, imports, "归湖", {"revenue": {day: {"0": {"r": 99, "s": 6}, "1": {"s": 7}}}}, "again")
            wb = load_workbook(dest)
            self.assertEqual([wb["归湖"][c].value for c in ("C2", "D2", "D3")], [-5, 6, 0])
            self.assertEqual(wb["清能原值"]["C2"].value, 99)
            self.assertEqual(wb["清能原值"].sheet_state, "hidden")
            self.assertEqual(wb["归湖"].freeze_panes, "C2")
            self.assertEqual(wb["归湖"].auto_filter.ref, "A1:H49")
            self.assertEqual(wb["归湖"]["C2"].number_format, "0.00####")
            self.assertEqual(wb["归湖"]["C2"].fill.fgColor.rgb[-6:], "FFE7AF")
            self.assertIsNone(wb["归湖"]["F2"].value)
            self.assertEqual([cell.value for cell in wb["归湖"]["B"][1:]], list(range(24)) * 2)
            wb.close()
            imports.pop()
            with self.assertRaisesRegex(ValueError, "未登记"):
                mod._store_station(folder, imports, "归湖", new, "again")

    def test_page_contract_and_catalog_fields(self) -> None:
        from toolbox.page_contracts import requires_qingneng
        from toolbox.runtime import ToolPaths
        from toolbox.service import ToolboxService
        from toolbox.service_catalog import desktop_catalog
        from toolbox.workflows import plan as plan_workflow, validate

        self.assertTrue(requires_qingneng("power-adjust", "fetch"))
        self.assertTrue(requires_qingneng("power-adjust", "login"))
        self.assertTrue(requires_qingneng("power-adjust", "fetch", {"override_username": "ignored"}))

        paths = ToolPaths(ROOT)
        self.assertEqual(
            plan_workflow(
                paths,
                "power-adjust",
                "fetch",
                {
                    "start_date": "2026-08-01",
                    "end_date": "2026-10-10",
                    "guihu_selected": True,
                    "tuolian_selected": False,
                    "haifeng_selected": False,
                },
            ),
            [],
        )

        catalog = {t["id"]: t for t in desktop_catalog(paths)}
        pa = catalog["power-adjust"]
        field_keys = [f["key"] for f in pa["fields"]]
        self.assertEqual(
            field_keys,
            ["start_date", "end_date", "guihu_selected", "tuolian_selected", "haifeng_selected"],
        )
        self.assertEqual([a["id"] for a in pa["actions"]], ["fetch", "login"])
        params = {"start_date": "2026-10-01", "end_date": "2026-10-05",
                  "fetch_dates": ["2026-10-05", "2026-10-01", "2026-10-05"]}
        self.assertEqual(validate(paths, "power-adjust", "fetch", params)["fetch_dates"],
                         ["2026-10-01", "2026-10-05"])
        with self.assertRaisesRegex(ValueError, "必须在开始和结束日期之间"):
            validate(paths, "power-adjust", "fetch", {**params, "fetch_dates": ["2026-10-06"]})
        with tempfile.TemporaryDirectory() as tmp:
            service = ToolboxService(Path(tmp))
            try:
                prepared = service.call("prepare_task", {
                    "tool_id": "power-adjust", "action": "fetch", "field_feedback": True, "values": params,
                })
                self.assertEqual(prepared["values"]["fetch_dates"], ["2026-10-01", "2026-10-05"])
            finally:
                service.registry.shutdown(timeout=5)

    def test_fill_xlsx_decl_atomic_and_readback(self) -> None:
        exp_mod = _load_module("pa_exp_test", ROOT / "modules/analysis/power_adjust/export_templates.py")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "decl_tpl.xlsx"
            dest = base / "decl_out.xlsx"
            wb = Workbook()
            ws = wb.active
            ws.cell(1, 1, dt.date(2026, 10, 1))
            for h in range(24):
                ws.cell(h + 2, 10, 1.0)
            wb.save(src)
            res = exp_mod.fill_xlsx_decl(src, {6: 0.92, 12: 1.08}, dest, a1_date="2026-11-05", coef_col=10)
            self.assertTrue(res["verified"])
            out_wb = load_workbook(dest)
            try:
                ows = out_wb.active
                a1 = ows.cell(1, 1).value
                self.assertEqual(a1.date() if isinstance(a1, dt.datetime) else a1, dt.date(2026, 11, 5))
                self.assertAlmostEqual(ows.cell(8, 10).value, 0.92, places=4)
                self.assertAlmostEqual(ows.cell(14, 10).value, 1.08, places=4)
            finally:
                out_wb.close()

    def test_collect_uses_request_context_and_trade_api_only(self) -> None:
        from contextlib import nullcontext

        mod = _load_module("pa_fast_fetch_test", ROOT / "modules/analysis/power_adjust/fetch_power_adjust.py")
        playwright = Mock()
        api_req = Mock()
        playwright.request.new_context.return_value = api_req

        auth = Mock()
        auth.AUTH_STATE_PATH = Path(tempfile.gettempdir()) / "nonexistent_pa_state.json"
        auth.playwright_proxy.return_value = None
        auth.AuthStateLock.return_value = nullcontext()
        auth.Config.side_effect = lambda **kw: kw
        auth.get_companies.return_value = [{"tenantId": "t1", "name": "潮州潮安光伏公司"}]
        auth.get_units.return_value = [{"id": "u1", "unitName": "华归光伏"}]
        auth.unit_display_name.return_value = "华归光伏"

        def fake_request(context, method, url, label, *, params=None):
            self.assertEqual(url, mod.TRADE_API)
            dt_type = params["dataType"]
            rows = []
            for d in ("2026-10-01", "2026-10-15"):
                if dt_type == 1:
                    rows.append({"unitId": "u1", "date": d, "dataType": 1,
                                 "electricity": [1.0] * 24, "acPrice": [100.0] * 24})
                else:
                    rows.append({"unitId": "u1", "date": d, "dataType": 2,
                                 "acPrice": [120.0] * 24})
            return {"data": {"unitDateList": rows}}

        auth.request_json_with_retry.side_effect = fake_request

        with patch.object(mod, "load_login_module", return_value=auth), \
             patch.object(mod, "prepare_browser_session", return_value=False), \
             patch("playwright.sync_api.sync_playwright", side_effect=lambda: nullcontext(playwright)):
            fetched, summary, errors = mod.collect_stations_data(
                ROOT,
                dt.date(2026, 10, 1),
                dt.date(2026, 10, 15),
                ["归湖"],
                username="u",
                password="p",
                log=Mock(),
            )

        # Must skip Chromium cold start and only make 2 batched TRADE_API calls (DA + RT)
        auth.launch_context.assert_not_called()
        playwright.request.new_context.assert_called_once_with()
        self.assertEqual(auth.request_json_with_retry.call_count, 2)
        auth.fetch_energy_rows.assert_not_called()
        auth.save_auth_state.assert_called_once()
        api_req.dispose.assert_called_once()
        self.assertEqual(errors, [])
        self.assertEqual(summary[0]["revenue_days"], 2)
        self.assertEqual(fetched["归湖"]["revenue"]["2026-10-01"]["0"]["r"], 100.0)
        self.assertEqual(fetched["归湖"]["revenue"]["2026-10-01"]["0"]["s"], 120.0)
        self.assertEqual(fetched["归湖"]["revenue"]["2026-10-01"]["0"]["g"], 1.0)
        self.assertIsNone(fetched["归湖"]["revenue"]["2026-10-01"]["0"]["af"])
        self.assertIsNone(fetched["归湖"]["revenue"]["2026-10-01"]["0"]["online"])

    def test_session_context_falls_back_to_browser_when_new_page_needed(self) -> None:
        mod = _load_module("pa_fallback_test", ROOT / "modules/analysis/power_adjust/fetch_power_adjust.py")
        playwright = Mock()
        api_req = Mock()
        playwright.request.new_context.return_value = api_req
        browser_ctx = Mock()

        auth = Mock()
        auth.AUTH_STATE_PATH = Path(tempfile.gettempdir()) / "nonexistent_pa_state.json"
        auth.playwright_proxy.return_value = None
        auth.launch_context.return_value = browser_ctx

        calls = []

        def fake_ensure_login(ctx, cfg):
            calls.append(ctx)
            if ctx is not browser_ctx:
                ctx.new_page()

        auth.ensure_login.side_effect = fake_ensure_login
        logs: list[str] = []

        with patch.object(mod, "prepare_browser_session", return_value=False):
            with mod._session_context(playwright, auth, {}, logs.append) as ctx:
                self.assertIs(ctx, browser_ctx)

        api_req.dispose.assert_called_once()
        auth.launch_context.assert_called_once_with(playwright, headless=True)
        auth.save_auth_state.assert_called_once_with(browser_ctx)
        browser_ctx.close.assert_called_once()
        self.assertTrue(any("无头浏览器" in msg for msg in logs))


if __name__ == "__main__":
    unittest.main()
