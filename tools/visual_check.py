#!/usr/bin/env python3
"""统一视觉验收渲染脚本：将 GPUI 界面、PDF 产物或 HTML 报告渲染为 PNG 供看图自检。

输出默认写入 `.toolbox/visual-checks/`（已被 `.gitignore` 忽略），不污染仓库。

用法：
    .venv\\Scripts\\python.exe tools/visual_check.py gpui --page market-table
    .venv\\Scripts\\python.exe tools/visual_check.py gpui --page market-table --page wps-writer --build
    .venv\\Scripts\\python.exe tools/visual_check.py pdf path/to/report.pdf --max-pages 4
    .venv\\Scripts\\python.exe tools/visual_check.py html path/to/report.html --full-page
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT_DIR = ROOT / ".toolbox" / "visual-checks"
DEFAULT_GPUI_DATA = ROOT / ".toolbox" / "gpui-test" / "data"
DEFAULT_BUILD_LOG = ROOT / ".toolbox" / "logs" / "gpui-build.log"


def catalog_tool_ids() -> list[str]:
    text = (ROOT / "电力工具箱" / "toolbox" / "tool_metadata.py").read_text(encoding="utf-8")
    return re.findall(r'ToolMetadata\(\s*"([^"]+)"', text)


def _is_monochrome(image) -> bool:
    extrema = image.convert("RGB").getextrema()
    return all(lo == hi for lo, hi in extrema)


def _find_window_for_pid(pid: int) -> int | None:
    user32 = ctypes.windll.user32
    found: list[int] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def enum_cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        proc_id = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc_id))
        if proc_id.value != pid:
            return True
        rect = wintypes.RECT()
        if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            if (rect.right - rect.left) >= 400 and (rect.bottom - rect.top) >= 300:
                found.append(hwnd)
                return False
        return True

    user32.EnumWindows(enum_cb, 0)
    return found[0] if found else None


def _window_rect(hwnd: int) -> tuple[int, int, int, int]:
    rect = wintypes.RECT()
    DWMWA_EXTENDED_FRAME_BOUNDS = 9
    try:
        dwmapi = ctypes.windll.dwmapi
        hr = dwmapi.DwmGetWindowAttribute(
            hwnd,
            DWMWA_EXTENDED_FRAME_BOUNDS,
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        if hr == 0 and rect.right > rect.left and rect.bottom > rect.top:
            return rect.left, rect.top, rect.right, rect.bottom
    except OSError:
        pass
    ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return rect.left, rect.top, rect.right, rect.bottom


def _capture_hwnd_printwindow(hwnd: int):
    from PIL import Image

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    width = rect.right - rect.left
    height = rect.bottom - rect.top
    if width <= 0 or height <= 0:
        raise RuntimeError("目标窗口尺寸无效。")

    hwnd_dc = user32.GetWindowDC(hwnd)
    mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
    bitmap = gdi32.CreateCompatibleBitmap(hwnd_dc, width, height)
    old_obj = gdi32.SelectObject(mem_dc, bitmap)
    try:
        PW_RENDERFULLCONTENT = 2
        ok = user32.PrintWindow(hwnd, mem_dc, PW_RENDERFULLCONTENT)
        if not ok:
            return None

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD),
                ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD),
                ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD),
            ]

        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = width
        bmi.biHeight = -height
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0  # BI_RGB
        buf = ctypes.create_string_buffer(width * height * 4)
        bits = gdi32.GetDIBits(mem_dc, bitmap, 0, height, buf, ctypes.byref(bmi), 0)
        if bits != height:
            return None
        return Image.frombuffer("RGBA", (width, height), buf, "raw", "BGRA", 0, 1).convert("RGB")
    finally:
        gdi32.SelectObject(mem_dc, old_obj)
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(hwnd, hwnd_dc)


def _capture_hwnd(hwnd: int):
    from PIL import ImageGrab

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass
    image = _capture_hwnd_printwindow(hwnd)
    if image is not None and not _is_monochrome(image):
        return image
    user32 = ctypes.windll.user32
    SW_RESTORE = 9
    user32.ShowWindow(hwnd, SW_RESTORE)
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.35)
    left, top, right, bottom = _window_rect(hwnd)
    return ImageGrab.grab(bbox=(left, top, right, bottom), all_screens=True)


def _cargo_executable() -> str:
    found = shutil.which("cargo")
    if found:
        return found
    candidate = Path.home() / ".cargo" / "bin" / "cargo.exe"
    if candidate.is_file():
        return str(candidate)
    raise RuntimeError(f"未找到 cargo，请安装 Rust 工具链或将 {candidate.parent} 加入 PATH。")


def _build_gpui(release: bool) -> Path:
    project = ROOT / "desktop" / "gpui"
    profile = "release" if release else "debug"
    target_dir = Path(os.environ["CARGO_TARGET_DIR"]) if os.environ.get("CARGO_TARGET_DIR") else project / "target"
    exe_path = target_dir / profile / "toolbox-gpui.exe"
    cmd = [_cargo_executable(), "build", "--locked"]
    if release:
        cmd.append("--release")
    DEFAULT_BUILD_LOG.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(cmd, cwd=project, capture_output=True, text=True, encoding="utf-8", errors="replace")
    DEFAULT_BUILD_LOG.write_text(result.stdout + "\n" + result.stderr, encoding="utf-8")
    if result.returncode != 0:
        tail = "\n".join((result.stderr or result.stdout).splitlines()[-30:])
        raise RuntimeError(f"cargo build 失败（完整日志：{DEFAULT_BUILD_LOG}）：\n{tail}")
    return exe_path


def _resolve_gpui_exe(release: bool, build: bool) -> Path:
    project = ROOT / "desktop" / "gpui"
    profile = "release" if release else "debug"
    target_dir = Path(os.environ["CARGO_TARGET_DIR"]) if os.environ.get("CARGO_TARGET_DIR") else project / "target"
    exe_path = target_dir / profile / "toolbox-gpui.exe"
    if build or not exe_path.is_file():
        return _build_gpui(release)
    return exe_path


def cmd_gpui(args: argparse.Namespace) -> int:
    if sys.platform != "win32":
        print("gpui 截屏仅支持 Windows。", file=sys.stderr)
        return 1
    valid_ids = catalog_tool_ids()
    pages = valid_ids if args.all else (args.page or ["online-energy"])
    unknown = [p for p in pages if p not in valid_ids and p != "task-center"]
    if unknown:
        print(f"未知工具页：{', '.join(unknown)}；可选：{', '.join(valid_ids)}", file=sys.stderr)
        return 2

    exe_path = _resolve_gpui_exe(args.release, args.build)
    py_exe = Path(args.python) if args.python else (ROOT / ".venv" / "Scripts" / "python.exe")
    if not py_exe.is_file():
        print(f"未找到 Python：{py_exe}", file=sys.stderr)
        return 1

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["TOOLBOX_PYTHON"] = str(py_exe.resolve())
    env["TOOLBOX_DATA_ROOT"] = str(Path(args.data_root).resolve())

    saved: list[Path] = []
    for page in pages:
        proc = subprocess.Popen(
            [str(exe_path), "--source", str(ROOT), "--page", page],
            cwd=ROOT,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            deadline = time.monotonic() + args.timeout
            hwnd = None
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    err = proc.stderr.read() if proc.stderr else ""
                    raise RuntimeError(f"GPUI 提前退出（code={proc.returncode}）：{err.strip()}")
                hwnd = _find_window_for_pid(proc.pid)
                if hwnd is not None:
                    break
                time.sleep(0.2)
            if hwnd is None:
                raise RuntimeError(f"等待 GPUI 窗口超时（{args.timeout}s），页面：{page}")
            time.sleep(args.settle)
            img = _capture_hwnd(hwnd)
            out_path = out_dir / f"gpui-{page}.png"
            img.save(out_path)
            saved.append(out_path)
            print(f"SAVED {out_path}")
        finally:
            if proc.poll() is None:
                hwnd = _find_window_for_pid(proc.pid)
                if hwnd is not None:
                    WM_CLOSE = 0x0010
                    ctypes.windll.user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
    print(f"完成 GPUI 截屏 {len(saved)} 张，目录：{out_dir}")
    return 0


def cmd_pdf(args: argparse.Namespace) -> int:
    import pypdfium2 as pdfium

    pdf_path = Path(args.input).resolve()
    if not pdf_path.is_file():
        print(f"未找到 PDF 文件：{pdf_path}", file=sys.stderr)
        return 1
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    doc = pdfium.PdfDocument(str(pdf_path))
    total = len(doc)
    if args.pages:
        indices = sorted({int(p.strip()) - 1 for p in args.pages.split(",") if p.strip()})
        bad = [i + 1 for i in indices if i < 0 or i >= total]
        if bad:
            print(f"页码越界（共 {total} 页）：{bad}", file=sys.stderr)
            return 2
    else:
        indices = list(range(min(total, args.max_pages)))

    stem = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", pdf_path.stem).strip("_") or "pdf"
    for idx in indices:
        page = doc[idx]
        bitmap = page.render(scale=args.scale)
        pil_image = bitmap.to_pil()
        out_path = out_dir / f"pdf-{stem}-p{idx + 1:02d}.png"
        pil_image.save(out_path)
        print(f"SAVED {out_path}")
    print(f"完成 PDF 渲染 {len(indices)}/{total} 页，目录：{out_dir}")
    return 0


def cmd_html(args: argparse.Namespace) -> int:
    from playwright.sync_api import sync_playwright

    html_path = Path(args.input).resolve()
    if not html_path.is_file():
        print(f"未找到 HTML 文件：{html_path}", file=sys.stderr)
        return 1
    m = re.fullmatch(r"(\d+)x(\d+)", args.viewport.strip().lower())
    if not m:
        print(f"无效 viewport `{args.viewport}`，请使用 宽x高（如 1440x900）。", file=sys.stderr)
        return 2
    width, height = int(m.group(1)), int(m.group(2))
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", html_path.stem).strip("_") or "page"
    out_path = out_dir / f"html-{stem}.png"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": width, "height": height})
            page.goto(html_path.as_uri(), wait_until="networkidle", timeout=args.timeout * 1000)
            if args.wait_ms > 0:
                page.wait_for_timeout(args.wait_ms)
            page.screenshot(path=str(out_path), full_page=args.full_page)
        finally:
            browser.close()
    print(f"SAVED {out_path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="渲染 GPUI 界面 / PDF / HTML 为 PNG 供视觉自检")
    sub = parser.add_subparsers(dest="kind", required=True)

    p_gpui = sub.add_parser("gpui", help="拉起 GPUI 源码测试窗口并截取指定工具页")
    p_gpui.add_argument("--page", action="append", default=[], help="工具 ID，可重复指定（默认 online-energy）")
    p_gpui.add_argument("--all", action="store_true", help="截取全部 16 个工具页")
    p_gpui.add_argument("--build", action="store_true", help="截屏前先执行 cargo build --locked")
    p_gpui.add_argument("--release", action="store_true", help="使用 release 产物")
    p_gpui.add_argument("--python", default="", help="Python 解释器路径（默认 .venv）")
    p_gpui.add_argument("--data-root", default=str(DEFAULT_GPUI_DATA), help="测试数据目录")
    p_gpui.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="截图输出目录")
    p_gpui.add_argument("--settle", type=float, default=2.2, help="窗口出现后等待渲染稳定秒数")
    p_gpui.add_argument("--timeout", type=float, default=20.0, help="等待窗口出现超时秒数")
    p_gpui.set_defaults(func=cmd_gpui)

    p_pdf = sub.add_parser("pdf", help="用 pypdfium2 将 PDF 逐页渲染为 PNG")
    p_pdf.add_argument("input", help="PDF 文件路径")
    p_pdf.add_argument("--pages", default="", help="1-based 页码列表，如 1,2,3")
    p_pdf.add_argument("--max-pages", type=int, default=6, help="未指定 --pages 时最多渲染页数")
    p_pdf.add_argument("--scale", type=float, default=2.0, help="渲染缩放倍率（默认 2.0）")
    p_pdf.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="截图输出目录")
    p_pdf.set_defaults(func=cmd_pdf)

    p_html = sub.add_parser("html", help="用 Playwright Chromium 截取本地 HTML 页面")
    p_html.add_argument("input", help="本地 HTML 文件路径")
    p_html.add_argument("--viewport", default="1440x900", help="视口尺寸 宽x高（默认 1440x900）")
    p_html.add_argument("--full-page", action="store_true", help="截取整页长图")
    p_html.add_argument("--wait-ms", type=int, default=600, help="页面加载后额外等待毫秒数")
    p_html.add_argument("--timeout", type=int, default=30, help="加载超时秒数")
    p_html.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="截图输出目录")
    p_html.set_defaults(func=cmd_html)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
