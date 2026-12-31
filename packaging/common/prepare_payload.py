"""Source selection and resource helpers used by the Windows payload builder."""

from __future__ import annotations
import hashlib
import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "desktop_build_support", Path(__file__).with_name("build_support.py")
)
build_support = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build_support)


MODULE_DIRECTORIES = {"core", "shared", "modules"}

# Fixed runtime inputs, including templates used indirectly by renderers.
REQUIRED_RUNTIME_ASSETS = tuple(map(Path, (
    "modules/analysis/section_analysis/node_topology.md",
    "modules/analysis/section_analysis/src/region_curves.js",
    "modules/analysis/section_analysis/src/region_curves.css",
    "modules/analysis/section_analysis/data/500kv_node_positions.json",
    "modules/analysis/section_analysis/data/500kv_node_position_candidates.json",
    "modules/analysis/section_analysis/wiring_diagram.png",
    "modules/analysis/section_analysis/tools/anchor_calibrator/index.html",
    "modules/analysis/section_analysis/tools/anchor_calibrator/app.js",
    "modules/analysis/section_analysis/tools/anchor_calibrator/styles.css",
    "modules/analysis/section_analysis/tools/topology_editor/index.html",
    "modules/analysis/section_analysis/tools/topology_editor/app.js",
    "modules/analysis/section_analysis/tools/topology_editor/style.css",
    "modules/analysis/section_analysis/tools/editor_dialog.js",
    "modules/analysis/section_analysis/tools/editor_theme.css",
    "modules/analysis/section_analysis/tools/layer_review/app.js",
    "modules/analysis/section_analysis/tools/layer_review/index.html",
    "modules/analysis/section_analysis/tools/layer_review/offline.js",
    "modules/analysis/section_analysis/tools/layer_review/store.js",
    "modules/analysis/section_analysis/tools/layer_review/styles.css",
    "modules/collectors/wind_forecast/fonts/NotoSerifSC.ttf",
    "modules/reports/daily_report/templates/daily_production_report.docx",
    "modules/reports/daily_report/scripts/load_compare_subject_map.json",
    "modules/upload/wps_writer/wps_excel_to_kdocs_config.defaults.json",
    "modules/upload/private_batch_upload/upload.config.defaults.json",
    "modules/upload/group_upload/templates/provincial_data_template.xlsx",
    "modules/reports/daily_pdf_parser/gd_pdf_tool/recognize_image_labels.ps1",
    "modules/reports/market_report/gd_power_report/templates/legacy_print_report.css",
    "modules/reports/market_report/gd_power_report/templates/legacy_concise_report.css",
    "modules/reports/market_report/gd_power_report/templates/legacy_print_report.html.j2",
    "modules/reports/market_report/gd_power_report/templates/legacy_concise_report.html.j2",
    "modules/reports/market_report/gd_power_report/templates/report_logo.html.j2",
    "modules/reports/market_report/gd_power_report/templates/metric_card_layout.js.j2",
    "desktop/assets/app-icon-256.png",
)))
FORECAST_SEED = Path("modules/analysis/guangdong_price/输出/广东电价数据总表.xlsx")


def validate_runtime_assets(source: Path) -> None:
    for relative in REQUIRED_RUNTIME_ASSETS:
        path = source / relative
        if not path.is_file() or not path.stat().st_size or (
            path.suffix == ".md" and not path.read_text(encoding="utf-8").strip()
        ):
            raise FileNotFoundError(f"打包缺少必需功能资源或文件为空：{relative}")


# Windows 安装包现通过 `playwright install chromium --only-shell` 仅内置轻量无头
# `chromium_headless_shell`（可见登录窗口改用系统 Edge/Chrome）。若运行目录中仍存在
# ffmpeg、非简中/英文 locales 或无用辅助进程，继续安全瘦身。
BROWSER_KEPT_LOCALES = frozenset({"zh-CN.pak", "en-US.pak"})
BROWSER_DROPPED_EXECUTABLES = ("chrome_proxy.exe", "chrome_pwa_launcher.exe",
                               "notification_helper.exe")


def _tree_size(path: Path) -> int:
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def prune_browser_runtime(browsers: Path) -> dict[str, int]:
    """Trim Playwright browser payload the toolbox never loads.

    只删除确实用不到的静态文件，保留 `INSTALLATION_COMPLETE` 与全部 dll／pak，
    因此浏览器行为不变；安装包因此少约 20 MB（locales 为主）。
    """
    if not browsers.is_dir():
        return {}
    saved: dict[str, int] = {}
    for folder in sorted(browsers.glob("ffmpeg-*")):
        saved[f"ffmpeg:{folder.name}"] = _tree_size(folder)
        shutil.rmtree(folder)
    for folder in sorted(browsers.glob("chromium*")):
        for locales in sorted(folder.glob("chrome-*/locales")):
            removed = 0
            for pak in locales.glob("*.pak"):
                if pak.name not in BROWSER_KEPT_LOCALES:
                    removed += pak.stat().st_size
                    pak.unlink()
            if removed:
                saved[f"locales:{folder.name}"] = removed
        for binary in folder.glob("chrome-*/*.exe"):
            if binary.name in BROWSER_DROPPED_EXECUTABLES:
                saved[f"exe:{binary.name}"] = binary.stat().st_size
                binary.unlink()
    return saved


def prepare_forecast_seed(defaults: Path, workbook: Path | None = None) -> Path:
    """Ship a byte-preserving initial workbook; never manage users' live data."""
    from migrate_forecast_data import copy_atomic, resolve_paths
    from openpyxl import load_workbook

    if workbook is None:
        configured = os.environ.get("FORECAST_MASTER_WORKBOOK")
        url = os.environ.get("FORECAST_MASTER_URL")
        if configured:
            workbook = Path(configured).expanduser()
        elif url:
            expected = os.environ.get("FORECAST_MASTER_SHA256", "")
            if len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
                raise ValueError("下载预测总表必须设置有效的 FORECAST_MASTER_SHA256")
            workbook = build_support.download(
                url, ROOT / "dist/tauri-build/forecast" / expected / "master.xlsx", expected,
            )
        else:
            workbook = resolve_paths(ROOT / "modules/analysis/guangdong_price")["masterWorkbook"]
    workbook = Path(workbook)
    if not workbook.is_file():
        raise FileNotFoundError("打包缺少电价预测总数据表，请提供 --forecast-workbook 或 FORECAST_MASTER_WORKBOOK")
    book = load_workbook(workbook, read_only=True, data_only=True)
    try:
        sheet = book["整合数据"] if "整合数据" in book.sheetnames else book.worksheets[0]
        rows = sheet.iter_rows(values_only=True)
        headers = next(rows, ())
        if not {"日期", "时刻", "全省日前平均电价"}.issubset(headers) or next(rows, None) is None:
            raise ValueError("预测总表缺少必要字段或数据行")
    finally:
        book.close()
    target = defaults / FORECAST_SEED
    copy_atomic(workbook, target)
    return target


def runtime_source(relative: Path) -> bool:
    if not build_support.exportable(relative):
        return False
    if relative.as_posix() in {
        'desktop/python/windows_update.py', 'desktop/python/windows_delta.py',
        'desktop/python/gpui_update.py', 'desktop/python/native_bridge.py',
    }:
        return True
    if relative.as_posix() in {"desktop/python/service_bridge.py", "desktop/python/service_compat.py", "desktop/python/task_worker.py", "desktop/python/github_update.py", "desktop/python/delta_update.py", "desktop/assets/app-icon-256.png"}:
        return True
    if len(relative.parts) == 1:
        return False
    return (relative.parts[0] in MODULE_DIRECTORIES
            and not {"tests", "docs", "scripts-dev"}.intersection(relative.parts)
            and not relative.name.startswith("test_")
            and relative.suffix.lower() != ".command")


def prepare_defaults(source: Path, defaults: Path) -> None:
    """Build first-install settings separately from mutable user configuration."""
    shutil.rmtree(defaults, ignore_errors=True)
    defaults.mkdir(parents=True)
    for example in source.rglob("config.example.json"):
        raw = json.loads(example.read_text(encoding="utf-8"))
        for key in ("username", "password"):
            if key in raw:
                raw[key] = ""
        example.write_text(
            json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        path = defaults / example.relative_to(source).with_name("config.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    wps_source = source / "modules/upload/wps_writer/wps_excel_to_kdocs_config.defaults.json"
    wps_target = defaults / "modules/upload/wps_writer/wps_excel_to_kdocs_config.json"
    wps_target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(wps_source, wps_target)
    upload_config = Path("modules/upload/private_batch_upload/upload.config.defaults.json")
    upload_target = defaults / upload_config.with_name("upload.config.json")
    upload_target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source / upload_config, upload_target)
