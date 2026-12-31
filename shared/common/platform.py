"""Small OS boundaries shared by the unchanged Tk UI and business tools."""
from __future__ import annotations

from contextlib import contextmanager
import os
import json
import hashlib
import shutil
from pathlib import Path
import subprocess
import sys


def hidden_process_options():
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def terminate_windows_process(pid: int, *, force: bool = False, timeout: float = 5):
    """Close one verified process tree; the caller verifies browser ownership."""
    if pid <= 0:
        raise ValueError("Process ID must be positive")
    command = ["taskkill.exe", "/PID", str(pid), "/T"]
    if force:
        command.append("/F")
    return subprocess.run(command, capture_output=True, timeout=timeout,
                          **hidden_process_options())


def detached_browser_process_options():
    """Keep the persistent WPS browser outside a short-lived worker's job."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_BREAKAWAY_FROM_JOB}
    return {"start_new_session": True}


def source_restart_available() -> bool:
    """Only source runs own their GUI process; desktop builds are managed by the host."""
    return not any(os.environ.get(name) for name in (
        "TOOLBOX_HOST_PID", "TOOLBOX_INSTALLED",
    ))


def relaunch_source_app(launcher: Path, *, cwd: Path) -> int:
    """Start a detached source-mode GUI with the current interpreter and environment."""
    python = Path(sys.executable)
    if os.name == "nt":
        pythonw = python.with_name("pythonw.exe")
        if pythonw.is_file():
            python = pythonw
    command = [str(python), str(launcher)]
    environment = dict(os.environ)
    streams = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
               "stderr": subprocess.DEVNULL}
    try:
        process = subprocess.Popen(command, cwd=str(cwd), env=environment,
                                   **detached_browser_process_options(), **streams)
    except OSError:
        if os.name != "nt":
            raise
        # Some hosts forbid breaking away from the job; a hidden child still
        # outlives this window on Windows.
        process = subprocess.Popen(command, cwd=str(cwd), env=environment,
                                   **hidden_process_options(), **streams)
    return process.pid


def configure_dpi():
    """Ask Windows for physical display metrics before constructing Tk windows."""
    if os.name == "nt":
        import ctypes
        try:
            ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except AttributeError:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)


def windows_high_contrast() -> bool:
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes

    class HighContrast(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwFlags", wintypes.DWORD), ("scheme", wintypes.LPWSTR)]

    contrast = HighContrast()
    contrast.cbSize = ctypes.sizeof(contrast)
    return bool(ctypes.windll.user32.SystemParametersInfoW(0x0042, contrast.cbSize, ctypes.byref(contrast), 0)
                and contrast.dwFlags & 1)


def window_scale(root) -> float:
    """Return the DPI scale Tk applies to window geometry.

    After configure_dpi() Windows Tk reports geometry in physical pixels,
    while the window constants are designed at 96 DPI.  Without this factor
    a 1480x900 window looks like 987x600 on a 150% display.
    """
    if os.name != "nt":
        return 1.0
    try:
        return max(1.0, float(root.winfo_fpixels("1i")) / 96.0)
    except Exception:
        return 1.0


def windows_work_area(widget=None) -> tuple[int, int, int, int] | None:
    """Return the widget monitor or primary work area ``(x, y, width, height)`` in physical pixels.

    ``SPI_GETWORKAREA`` already excludes the taskbar, so sizing a window from
    it keeps the status bar on screen.  Returns ``None`` outside Windows or
    when the query fails, in which case callers fall back to the full screen.
    """
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    class _Rect(ctypes.Structure):
        _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                    ("right", wintypes.LONG), ("bottom", wintypes.LONG)]

    rect = _Rect()
    try:
        if widget is not None:
            class MonitorInfo(ctypes.Structure):
                _fields_ = [("size", wintypes.DWORD), ("monitor", _Rect),
                            ("work", _Rect), ("flags", wintypes.DWORD)]

            user32 = ctypes.windll.user32
            monitor_from_window = user32.MonitorFromWindow
            monitor_from_window.argtypes = (wintypes.HWND, wintypes.DWORD)
            monitor_from_window.restype = wintypes.HANDLE
            get_monitor_info = user32.GetMonitorInfoW
            get_monitor_info.argtypes = (wintypes.HANDLE, ctypes.POINTER(MonitorInfo))
            info = MonitorInfo(size=ctypes.sizeof(MonitorInfo))
            monitor = monitor_from_window(widget.winfo_id(), 2)
            if monitor and get_monitor_info(monitor, ctypes.byref(info)):
                area = info.work
                return area.left, area.top, area.right - area.left, area.bottom - area.top
        if not ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
            return None
    except Exception:
        return None
    width, height = rect.right - rect.left, rect.bottom - rect.top
    if width <= 0 or height <= 0:
        return None
    return rect.left, rect.top, width, height


def windows_frame_metrics() -> tuple[int, int]:
    """Return the extra width and height a resizable frame adds to the client area.

    Tk's ``geometry()`` sets the client size; the title bar and borders are
    added on top of it, so limiting only the client area still lets the window
    hang off the bottom of the screen.
    """
    if os.name != "nt":
        return 0, 0
    import ctypes
    user32 = ctypes.windll.user32
    padded = user32.GetSystemMetrics(92)  # SM_CXPADDEDBORDER
    frame_width = 2 * (user32.GetSystemMetrics(32) + padded)  # SM_CXSIZEFRAME
    frame_height = user32.GetSystemMetrics(4) + 2 * (user32.GetSystemMetrics(33) + padded)
    return max(0, frame_width), max(0, frame_height)


def process_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
    # os.kill(pid, 0) terminates a Windows process; use a query-only handle.
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x100000, False, pid)
    if not handle:
        return ctypes.get_last_error() == 5  # Access denied is not proof of exit.
    try:
        return kernel.WaitForSingleObject(handle, 0) == 258
    finally:
        kernel.CloseHandle(handle)


def _windows_system_directory() -> Path | None:
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.GetSystemDirectoryW.argtypes = [wintypes.LPWSTR, wintypes.UINT]
        kernel.GetSystemDirectoryW.restype = wintypes.UINT
        buffer = ctypes.create_unicode_buffer(32768)
        count = kernel.GetSystemDirectoryW(buffer, len(buffer))
        if 0 < count < len(buffer):
            return Path(buffer.value)
    for variable in ('SystemRoot', 'WINDIR'):
        if root := os.environ.get(variable):
            return Path(root) / 'System32'
    return None


def windows_powershell_executable() -> Path:
    """Find the Windows component even when a desktop launch has no shell PATH."""
    system = _windows_system_directory()
    if system is not None:
        candidate = system / 'WindowsPowerShell/v1.0/powershell.exe'
        if candidate.is_file():
            return candidate
    if discovered := shutil.which('powershell.exe'):
        return Path(discovered).resolve()
    raise RuntimeError('未找到 Windows PowerShell，无法执行系统检查；请检查 Windows 系统组件是否完整。')


def windows_system_environment() -> dict[str, str]:
    environment = dict(os.environ)
    if system := _windows_system_directory():
        # PowerShell itself needs these for startup. Repair only its environment;
        # do not change the user's PATH or machine settings.
        for variable in ('SYSTEMROOT', 'WINDIR'):
            if not environment.get(variable):
                environment[variable] = str(system.parent)
    return environment


def windows_browser_processes(pid: int | None = None) -> list[dict]:
    """Query command lines only when starting/reconnecting the dedicated browser."""
    condition = f"ProcessId={int(pid)}" if pid is not None else "Name='chrome.exe' OR Name='msedge.exe'"
    script = ("[Console]::OutputEncoding=[Text.UTF8Encoding]::new(); "
              f"@(Get-CimInstance Win32_Process -Filter \"{condition}\" | "
              "Select-Object ProcessId,CommandLine) | ConvertTo-Json -Compress")
    result = subprocess.run([str(windows_powershell_executable()), "-NoProfile", "-NonInteractive", "-Command", script],
                            capture_output=True, text=True, encoding="utf-8", timeout=10,
                            check=True, env=windows_system_environment(), **hidden_process_options())
    rows = json.loads(result.stdout.strip() or "[]")
    return [rows] if isinstance(rows, dict) else rows


LEGACY_BROWSER_PROFILE_NAMES = frozenset({
    "wps-browser-profile",
    ".browser-profile",
    ".browser-profile-uploader",
})
MISSING_SYSTEM_BROWSER_MESSAGE = (
    "未找到可用的系统浏览器（Microsoft Edge 或 Google Chrome）。"
    "可见登录窗口需要本机已安装 Edge 或 Chrome，请先安装后重试。"
)


def find_windows_browser() -> Path | None:
    """Locate a visible system browser, preferring Microsoft Edge then Chrome."""
    roots = [
        Path(root)
        for variable in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")
        if (root := os.environ.get(variable))
    ]
    for relative in (
        "Microsoft/Edge/Application/msedge.exe",
        "Google/Chrome/Application/chrome.exe",
    ):
        for root in roots:
            path = root / relative
            if path.is_file():
                return path
    return None


def playwright_browsers_dir() -> Path | None:
    override = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if override and override not in {"0", ""}:
        return Path(override).expanduser()
    base = os.environ.get("LOCALAPPDATA")
    return Path(base) / "ms-playwright" if base else None


def find_playwright_headless_browser(cache_dir: Path | None = None) -> Path | None:
    """Locate a Playwright Chromium headless shell in the browser cache."""
    cache = cache_dir if cache_dir is not None else playwright_browsers_dir()
    if cache is None or not cache.is_dir():
        return None
    for folder in sorted(cache.glob("chromium_headless_shell-*")):
        for directory in ("chrome-win", "chrome-win64"):
            candidate = folder / directory / "headless_shell.exe"
            if candidate.is_file():
                return candidate
    return None


def playwright_proxy_from_env(target_url: str | None = None) -> dict[str, str] | None:
    """Build Playwright proxy settings from env, skipping proxy for loopback targets."""
    if target_url:
        from urllib.parse import urlparse
        if (urlparse(target_url).hostname or "").lower() in {"127.0.0.1", "localhost", "::1"}:
            return None
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy"):
        value = os.environ.get(name)
        if value:
            bypass_items = ["localhost", "127.0.0.1", "::1"]
            raw_no_proxy = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
            for item in raw_no_proxy.split(","):
                item = item.strip()
                if item and item not in bypass_items:
                    bypass_items.append(item)
            return {"server": value, "bypass": ",".join(bypass_items)}
    return None


def launch_playwright_browser(
    playwright,
    *,
    headless: bool,
    proxy: dict[str, str] | None = None,
    args: list[str] | None = None,
):
    """Launch bundled headless_shell for headless runs, or system Edge/Chrome for headed runs."""
    launch_options: dict = {"headless": headless}
    if proxy is not None:
        launch_options["proxy"] = proxy
    if args:
        launch_options["args"] = list(args)
    if headless:
        return playwright.chromium.launch(**launch_options)
    browser_path = find_windows_browser()
    if browser_path is None:
        raise RuntimeError(MISSING_SYSTEM_BROWSER_MESSAGE)
    launch_options["executable_path"] = str(browser_path)
    return playwright.chromium.launch(**launch_options)


def cleanup_legacy_profile_dir(profile_dir: Path, *, state_file: Path, log=None) -> bool:
    """Best-effort removal of a legacy browser profile directory once cookie state is saved."""
    try:
        state = Path(state_file)
        target = Path(profile_dir)
        if not state.is_file() or state.stat().st_size <= 0:
            return False
        if target.name not in LEGACY_BROWSER_PROFILE_NAMES:
            return False
        if target.is_symlink() or not target.is_dir():
            return False
        if target.resolve().parent != state.resolve().parent:
            return False
        shutil.rmtree(target)
    except OSError:
        return False
    if log is not None:
        log(f"已清理旧浏览器缓存目录：{target.name}")
    return True


def open_path(path: Path):
    os.startfile(str(path.resolve()))


def build_app_window_command(browser: Path, url: str, profile_dir: Path) -> list[str]:
    """Build Chromium/Edge --app flags with isolated profile and first-run maximize."""
    first_run = not (Path(profile_dir) / "Default" / "Preferences").is_file()
    command = [
        str(browser),
        f"--app={url}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
    ]
    if first_run:
        command.append("--start-maximized")
    return command


def _find_windows_for_pid(pid: int) -> list[int]:
    if os.name != "nt" or pid <= 0:
        return []
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    gw_owner = 4
    handles: list[int] = []
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def enum_proc(hwnd, _lparam):
        proc_id = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc_id))
        if proc_id.value == pid and user32.IsWindowVisible(hwnd) and not user32.GetWindow(hwnd, gw_owner):
            handles.append(int(hwnd))
        return True

    user32.EnumWindows(callback_type(enum_proc), 0)
    return handles


def focus_windows_for_pid(pid: int) -> bool:
    """Restore and bring the main visible window of a tracked browser PID to front."""
    handles = _find_windows_for_pid(pid)
    if not handles:
        return False
    import ctypes

    user32 = ctypes.windll.user32
    sw_show = 5
    sw_restore = 9
    hwnd = handles[0]
    user32.ShowWindow(hwnd, sw_restore if user32.IsIconic(hwnd) else sw_show)
    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)
    return True


def close_windows_for_pid(pid: int) -> int:
    """Request graceful close (WM_CLOSE) for visible top-level windows of a PID."""
    handles = _find_windows_for_pid(pid)
    if not handles:
        return 0
    import ctypes

    user32 = ctypes.windll.user32
    wm_close = 0x0010
    for hwnd in handles:
        user32.PostMessageW(hwnd, wm_close, 0, 0)
    return len(handles)


class BrowserAppWindow:
    """Manage a single Chromium/Edge --app window with fallback to default browser."""

    def __init__(
        self,
        profile_dir: Path,
        *,
        browser_finder=None,
        popen_factory=None,
        focus_fn=None,
        close_windows_fn=None,
        terminate_fn=None,
        fallback_open=None,
        is_windows: bool | None = None,
    ):
        self.profile_dir = Path(profile_dir)
        self._browser_finder = browser_finder or find_windows_browser
        self._popen_factory = popen_factory or subprocess.Popen
        self._focus_fn = focus_fn or focus_windows_for_pid
        self._close_windows_fn = close_windows_fn or close_windows_for_pid
        self._terminate_fn = terminate_fn or terminate_windows_process
        self._fallback_open = fallback_open
        self._is_windows = (os.name == "nt") if is_windows is None else bool(is_windows)
        self.process = None
        self.browser_path: Path | None = None

    def is_running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def _open_fallback(self, url: str) -> str:
        opener = self._fallback_open
        if opener is None:
            import webbrowser
            opener = webbrowser.open_new_tab
        if not opener(url):
            raise ValueError("无法打开默认浏览器，请检查系统默认浏览器设置。")
        return "browser"

    def open_or_focus(self, url: str) -> str:
        running = self.is_running()
        if running and self._focus_fn(self.process.pid):
            return "focused"

        if self._is_windows:
            browser = self._browser_finder()
            if browser is not None:
                self.profile_dir.mkdir(parents=True, exist_ok=True)
                command = build_app_window_command(Path(browser), url, self.profile_dir)
                try:
                    proc = self._popen_factory(
                        command,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                except OSError:
                    return self._open_fallback(url)
                if not running:
                    self.process = proc
                self.browser_path = Path(browser)
                return "app"

        return self._open_fallback(url)

    def close(self, *, timeout: float = 1.5) -> None:
        proc = self.process
        self.process = None
        if proc is None or proc.poll() is not None:
            return
        try:
            self._close_windows_fn(proc.pid)
        except OSError:
            pass
        try:
            proc.wait(timeout=timeout)
            return
        except (subprocess.TimeoutExpired, OSError):
            pass
        try:
            self._terminate_fn(proc.pid, force=True, timeout=3)
        except Exception:
            try:
                proc.terminate()
            except OSError:
                pass


@contextmanager
def directory_lock(directory: Path):
    """Nonblocking interprocess lock; kernel releases ownership on process exit."""
    if os.name != "nt":
        import fcntl
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(descriptor)
        return
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    identity = os.path.normcase(str(directory.resolve())).encode("utf-8")
    name = "ElectricityToolbox.Output." + hashlib.sha256(identity).hexdigest()
    handle = kernel.CreateMutexW(None, False, "Global\\" + name)
    if not handle and ctypes.get_last_error() == 5:  # ERROR_ACCESS_DENIED
        handle = kernel.CreateMutexW(None, False, "Local\\" + name)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    acquired = False
    try:
        status = kernel.WaitForSingleObject(handle, 0)
        if status == 258:
            raise BlockingIOError(32, "输出目录正在使用", str(directory))
        if status not in (0, 128):  # WAIT_OBJECT_0 or abandoned owner.
            raise ctypes.WinError(ctypes.get_last_error())
        acquired = True
        yield
    finally:
        if acquired:
            kernel.ReleaseMutex(handle)
        kernel.CloseHandle(handle)
