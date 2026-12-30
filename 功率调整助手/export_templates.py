"""Fill an XLSX declaration template atomically and verify saved values."""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from openpyxl import load_workbook


def _parse_iso_date(value: str | None) -> dt.date | None:
    if not value:
        return None
    text = str(value).strip().split(" ")[0].split("T")[0]
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        return None


def _load_template(src: Path):
    if src.suffix.lower() != ".xls":
        return load_workbook(src)
    # FileFormat 51 is an OOXML workbook. Never attach to the user's Excel session.
    script = r"""
$ErrorActionPreference = 'Stop'
$app = New-Object -ComObject Excel.Application
try {
    $app.Visible = $false
    $app.DisplayAlerts = $false
    $app.EnableEvents = $false
    $app.AutomationSecurity = 3
    $book = $app.Workbooks.Open($env:PA_SRC, 0, $true)
    try {
        $count = 0
        foreach ($sheet in $book.Worksheets) {
            if ($sheet.UsedRange.HasFormula -ne $false) {
                $count += $sheet.Cells.SpecialCells(-4123).Count
            }
        }
        $book.SaveAs($env:PA_DEST, 51)
        Write-Output $count
    } finally { $book.Close($false) }
} finally { $app.Quit() }
"""
    with tempfile.TemporaryDirectory(prefix="pa-convert-") as folder:
        converted = Path(folder) / "template.xlsx"
        try:
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                env={**os.environ, "PA_SRC": str(src.resolve()), "PA_DEST": str(converted)},
                capture_output=True, check=True, timeout=90, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            count = int(result.stdout.strip())
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise RuntimeError("旧版 .xls 模板转换失败，请检查本机 Excel，或另存为 .xlsx 后重新绑定。") from exc
        wb = load_workbook(converted)
        # Excel SpecialCells counts the whole merged area of a formula anchor.
        merged_extra = sum(
            area.size["rows"] * area.size["columns"] - 1
            for sheet in wb.worksheets for area in sheet.merged_cells.ranges
            if sheet.cell(area.min_row, area.min_col).data_type == "f"
        )
        if len(_formulas(wb)) + merged_extra != count:
            wb.close()
            raise RuntimeError("模板转换后公式数量不一致，请检查模板。")
        return wb


def _formulas(wb):
    return {(ws.title, cell.coordinate): getattr(cell.value, "text", cell.value)
            for ws in wb.worksheets for row in ws for cell in row if cell.data_type == "f"}


def _atomic_save_workbook(wb, dest: Path, verify) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".pa-export-", suffix=".xlsx", dir=dest.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        wb.save(tmp_path)
        verify(tmp_path)
        tmp_path.replace(dest)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def fill_xlsx_decl(
    src_path: str | Path,
    coef_by_hour: dict[str | int, float],
    save_path: str | Path,
    a1_date: str | dt.date | None = None,
    coef_col: int = 10,
    station: str | None = None,
) -> dict[str, Any]:
    src = Path(src_path)
    dest = Path(save_path)
    if dest.suffix.lower() != ".xlsx":
        raise ValueError("申报表请保存为 .xlsx")
    if dest.exists() and src.samefile(dest):
        raise ValueError("不能覆盖申报表模板")
    wb = _load_template(src)
    ws = wb.worksheets[0]
    stations = ("归湖", "鮀莲", "海风")
    if station in stations:
        for source in stations:
            if source != station and ws["T1"].value == f"{source}系数调整":
                ws["T1"] = f"{station}系数调整"
                if ws.title.startswith(source):
                    old = ws.title
                    ws.title = station + old[len(source):]
                    for sheet in wb.worksheets:
                        for row in sheet:
                            for cell in row:
                                if cell.data_type == "f" and isinstance(cell.value, str):
                                    cell.value = cell.value.replace(f"'{old}'!", f"'{ws.title}'!").replace(
                                        f"{old}!", f"{ws.title}!"
                                    )
                break
    formulas = _formulas(wb)

    target_date = a1_date if isinstance(a1_date, dt.date) else _parse_iso_date(a1_date)
    if target_date is not None:
        ws.cell(row=1, column=1, value=target_date)

    written: dict[int, float] = {}
    for raw_h, raw_v in coef_by_hour.items():
        if raw_v is None:
            continue
        h = int(raw_h)
        if 0 <= h <= 23:
            val = float(raw_v)
            ws.cell(row=h + 2, column=int(coef_col), value=val)
            written[h] = val

    def verify(path):
        verify_wb = load_workbook(path, data_only=False)
        try:
            if verify_wb.sheetnames != wb.sheetnames or _formulas(verify_wb) != formulas:
                raise RuntimeError("写后回读校验失败：工作表或公式发生变化")
            vws = verify_wb.worksheets[0]
            if vws["T1"].value != ws["T1"].value:
                raise RuntimeError("写后回读校验失败：场站标题发生变化")
            for cell in [ws["A1"], *(ws.cell(h + 2, coef_col) for h in written)]:
                if vws[cell.coordinate].number_format != cell.number_format:
                    raise RuntimeError(f"写后回读校验失败：{cell.coordinate} 显示格式变化")
            _verify_values(vws, target_date, written, coef_col)
        finally:
            verify_wb.close()

    try:
        _atomic_save_workbook(wb, dest, verify)
    finally:
        wb.close()

    return {
        "ok": True,
        "path": str(dest),
        "verified": True,
        "formula_count": len(formulas),
        "patched_cells": len(written) + (1 if target_date is not None else 0),
    }


def _verify_values(vws, target_date, written, coef_col):
    if target_date is not None:
        read_a1 = vws.cell(row=1, column=1).value
        if isinstance(read_a1, dt.datetime):
            read_a1 = read_a1.date()
        if read_a1 != target_date:
            raise RuntimeError(f"写后回读校验失败：A1 期望 {target_date}，实读 {read_a1}")
    for h, expected in written.items():
        actual = vws.cell(row=h + 2, column=int(coef_col)).value
        if actual is None or abs(float(actual) - expected) > 1e-4:
            raise RuntimeError(
                f"写后回读校验失败：第 {h + 2} 行第 {coef_col} 列期望 {expected}，实读 {actual}"
            )


def _main() -> int:
    try:
        raw = sys.stdin.read()
        req = json.loads(raw)
        action = req.get("action")
        if action == "fill_xlsx_decl":
            res = fill_xlsx_decl(
                req["src_path"],
                req.get("coef_by_hour") or {},
                req["save_path"],
                a1_date=req.get("a1_date"),
                coef_col=int(req.get("coef_col", 10)),
                station=req.get("station"),
            )
        else:
            raise ValueError(f"不支持的模板导出操作：{action}")
        sys.stdout.write(json.dumps(res, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        return 0
    except Exception as exc:
        sys.stdout.write(json.dumps({"error": str(exc)}, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        return 1


if __name__ == "__main__":
    raise SystemExit(_main())
