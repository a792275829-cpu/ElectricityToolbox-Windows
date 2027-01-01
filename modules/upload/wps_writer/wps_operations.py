"""WPS configuration, browser lifecycle and spreadsheet operations."""
from __future__ import annotations

import json
import math
import os
import re
import time as time_module
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal

from shared.common.cancellation import TaskCancelled, checkpoint
from shared.auth.credentials import write_private_json
from shared.common.platform import (
    cleanup_legacy_profile_dir,
    find_windows_browser,
    launch_playwright_browser,
    playwright_proxy_from_env,
    process_is_alive,
)
from shared.common.storage import data_path
from shared.wps.config import (
    get_column_letter,
    legacy_documents,
    normalize_browser_mode,
    parse_start_cell,
    range_from_cells,
    range_shape,
)

BASE_DIR = Path(__file__).resolve().parent


def __getattr__(name):
    """Keep the existing public browser symbols lazy for config-only callers."""
    if name not in ("sync_playwright", "PlaywrightTimeoutError"):
        raise AttributeError(name)
    try:
        from playwright.sync_api import TimeoutError as timeout_error, sync_playwright as factory
    except ImportError:
        factory, timeout_error = None, Exception
    return globals().setdefault(name, factory if name == "sync_playwright" else timeout_error)


def _browser_symbol(name):
    # Global name lookups inside a module don't invoke its __getattr__.
    return globals()[name] if name in globals() else __getattr__(name)

DATA_DIR = data_path(BASE_DIR)
CONFIG_PATH = DATA_DIR / "wps_excel_to_kdocs_config.json"
DEFAULT_CONFIG_PATH = BASE_DIR / "wps_excel_to_kdocs_config.defaults.json"
PROFILE_DIR = DATA_DIR / "wps-browser-profile"
WPS_AUTH_STATE_PATH = DATA_DIR / "wps-auth-state.json"
WPS_AUTH_STATE_SCHEMA = "wps_auth_state"
WPS_AUTH_STATE_VERSION = 1
WPS_AUTH_COOKIE_DOMAINS = ("kdocs.cn", "wps.cn")
WPS_AUTH_COOKIE_FIELDS = (
    "name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite",
)
WPS_CHROME_PID_PATH = DATA_DIR / "wps-chrome.pid"
WPS_CHROME_STATE_PATH = DATA_DIR / "wps-chrome-state.json"
MAX_RECENT_URLS = 10
CDP_CONNECT_TIMEOUT_MS = 15000
WPS_LOGIN_STATUS_URL = "https://account.kdocs.cn/api/v3/islogin"
WPS_LOGIN_TIMEOUT_SECONDS = 300.0
WPS_OPERATION_TIMEOUT_SECONDS = 180
WPS_INTERFACE_TIMEOUT_SECONDS = 20


def bounded_wps_script(script: str, timeout_seconds: float) -> str:
    # WPS SDK promises (save/Value) may never settle. A timeout
    # rejects the caller, while checks after every SDK await prevent the
    # suspended writer from resuming mutations if the SDK later recovers.
    return """async (payload) => {
      const deadline = Date.now() + __TIMEOUT_MS__;
      let expired = false;
      let stage = '连接表格接口';
      const timeoutError = (reason = '整批操作超过总时限') => new Error('WPS_OPERATION_TIMEOUT: ' + reason + '：' + stage);
      const checkActive = () => {
        if (expired || Date.now() >= deadline) {
          expired = true;
          throw timeoutError();
        }
      };
      const progress = (message) => {
        checkActive();
        if (stage === message) return;
        stage = message;
        console.info('TOOLBOX_WPS_PROGRESS=' + message);
      };
      const waitFor = async (value, message) => {
        progress(message);
        let interfaceTimer;
        try {
          const result = await Promise.race([
            Promise.resolve(value),
            new Promise((_, reject) => {
              interfaceTimer = setTimeout(() => {
                expired = true;
                reject(timeoutError('单次接口连续无响应超过 __INTERFACE_TIMEOUT_SECONDS__ 秒'));
              }, __INTERFACE_TIMEOUT_MS__);
            })
          ]);
          checkActive();
          return result;
        } finally { clearTimeout(interfaceTimer); }
      };
      const operation = (__OPERATION__);
      let timer;
      try {
        return await Promise.race([
          Promise.resolve().then(() => operation(payload)),
          new Promise((_, reject) => {
            timer = setTimeout(() => { expired = true; reject(timeoutError()); }, __TIMEOUT_MS__);
          })
        ]);
      } finally { clearTimeout(timer); }
    }""".replace("__TIMEOUT_MS__", str(max(1, round(timeout_seconds * 1000)))).replace(
        "__INTERFACE_TIMEOUT_MS__", str(max(1, round(WPS_INTERFACE_TIMEOUT_SECONDS * 1000)))
    ).replace("__INTERFACE_TIMEOUT_SECONDS__", str(WPS_INTERFACE_TIMEOUT_SECONDS)).replace("__OPERATION__", script)


@dataclass
class MappingRow:
    kdocs_url: str
    local_file: str
    source_sheet: str
    source_start: str
    source_end: str
    target_sheet: str
    target_start: str
    target_end: str
    source_type: str = "excel"
    source_url: str = ""


@dataclass
class RegionRow:
    source_sheet: str
    source_start: str
    source_end: str
    target_sheet: str
    target_start: str
    target_end: str


@dataclass
class DocumentConfig:
    name: str
    kdocs_url: str
    local_file: str
    regions: list[RegionRow]
    source_type: str = "excel"
    source_url: str = ""


@dataclass
class PreparedMapping:
    index: int
    kdocs_url: str
    workbook_path: str
    source_sheet: str
    source_range: str
    target_sheet: str
    target_start: str
    target_range: str
    rows: int
    cols: int
    values: list[list[Any]]


@dataclass(frozen=True)
class WpsLoginStatus:
    state: str
    message: str


def _parse_wps_login_payload(status_code: int, data: Any) -> WpsLoginStatus:
    if status_code == 401 or (isinstance(data, dict) and data.get("result") == "userNotLogin"):
        return WpsLoginStatus("logged_out", "未登录或登录已失效，请点击“登录 WPS”。")
    if not isinstance(data, dict):
        return WpsLoginStatus("unknown", "暂时无法确认，请稍后刷新登录状态。")
    if status_code == 200 and data.get("result") == "ok" and data.get("userid"):
        return WpsLoginStatus("logged_in", "已登录")
    return WpsLoginStatus("unknown", "暂时无法确认，请检查网络后刷新登录状态。")


def read_wps_login_status(context) -> WpsLoginStatus:
    """Confirm the current browser session with WPS, without exposing account data."""
    response = context.request.get(WPS_LOGIN_STATUS_URL, timeout=10000, max_redirects=0)
    try:
        data = response.json()
    except ValueError:
        data = None
    return _parse_wps_login_payload(response.status, data)


def _usable_wps_cookies(cookies) -> list[dict[str, Any]]:
    if not isinstance(cookies, list):
        return []
    now = time_module.time()
    usable = []
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        name, value = cookie.get("name"), cookie.get("value")
        if not isinstance(name, str) or not name or not isinstance(value, str):
            continue
        if any(ch in name or ch in value for ch in ("\r", "\n", ";")):
            continue
        domain = str(cookie.get("domain") or "").removeprefix(".").lower()
        if not any(domain == base or domain.endswith("." + base) for base in WPS_AUTH_COOKIE_DOMAINS):
            continue
        expires = cookie.get("expires")
        if isinstance(expires, (int, float)) and 0 < expires <= now:
            continue
        usable.append({key: cookie[key] for key in WPS_AUTH_COOKIE_FIELDS if key in cookie})
    return usable


def wps_login_cookies(context) -> list[dict[str, Any]]:
    """Return only the cookies that carry the WPS/KDocs login session."""
    try:
        cookies = context.cookies()
    except Exception:
        return []
    return _usable_wps_cookies(cookies)


def save_wps_auth_state(context, log=lambda _message: None) -> bool:
    """Return True only if a new snapshot was written and verified."""
    return _persist_wps_auth_state(context, log) == "saved"


def _persist_wps_auth_state(context, log) -> Literal["saved", "unchanged", "failed"]:
    cookies = wps_login_cookies(context)
    if not cookies:
        log("WPS 登录状态未能保存，未读取到有效的登录凭据。")
        return "failed"
    if load_wps_auth_cookies() == cookies:
        return "unchanged"
    payload = {
        "schema": WPS_AUTH_STATE_SCHEMA,
        "version": WPS_AUTH_STATE_VERSION,
        "saved_at": datetime.now().isoformat(timespec="seconds"),
        "cookies": cookies,
    }
    try:
        write_private_json(WPS_AUTH_STATE_PATH, payload)
    except OSError:
        log("WPS 登录状态未能保存，请检查数据目录写入权限和可用空间。")
        return "failed"
    if load_wps_auth_cookies() != cookies:
        log("WPS 登录状态未能保存，回读校验失败。")
        return "failed"
    cleanup_legacy_wps_artifacts(log)
    return "saved"


def cleanup_legacy_wps_artifacts(log=None) -> bool:
    """Best-effort removal of legacy wps-browser-profile and PID/state files after cookie save."""
    metadata = (WPS_CHROME_PID_PATH, WPS_CHROME_STATE_PATH)
    try:
        if not WPS_AUTH_STATE_PATH.is_file() or WPS_AUTH_STATE_PATH.stat().st_size <= 0:
            return False
        # Either record may be the only surviving reference to a running owner.
        for path in metadata:
            if not path.exists():
                continue
            if path.is_symlink() or path.resolve().parent != WPS_AUTH_STATE_PATH.resolve().parent:
                return False
            raw = path.read_text(encoding="utf-8")
            pid = int(raw if path == WPS_CHROME_PID_PATH else json.loads(raw)["pid"])
            if pid <= 0 or process_is_alive(pid):
                return False
        removed = cleanup_legacy_profile_dir(PROFILE_DIR, state_file=WPS_AUTH_STATE_PATH, log=log)
        if not removed and (PROFILE_DIR.exists() or PROFILE_DIR.is_symlink()):
            return False
        for path in metadata:
            path.unlink(missing_ok=True)
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return False
    return removed


def load_wps_auth_cookies() -> list[dict[str, Any]]:
    """Read the saved WPS cookies, dropping anything already expired."""
    try:
        payload = json.loads(WPS_AUTH_STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(payload, dict) or payload.get("schema") != WPS_AUTH_STATE_SCHEMA:
        return []
    return _usable_wps_cookies(payload.get("cookies"))


def reload_wps_pages(context) -> int:
    """Reload already opened KDocs/WPS pages after cookies were re-applied.

    A restarted browser loads its start page before the saved cookies are put
    back, so that page still shows the logged-out state until it reloads.
    """
    reloaded = 0
    try:
        pages = list(context.pages)
    except Exception:
        return 0
    for page in pages:
        try:
            if not any(domain in page.url for domain in WPS_AUTH_COOKIE_DOMAINS):
                continue
            page.reload(wait_until="commit", timeout=15000)
            reloaded += 1
        except Exception:
            continue
    return reloaded


def restore_wps_auth_state(context) -> int:
    """Re-apply the saved login cookies to a freshly started browser."""
    cookies = load_wps_auth_cookies()
    if not cookies:
        return 0
    # Match on name and domain only: a cookie the browser already holds may be
    # fresher than the saved copy, so it must not be overwritten.
    present = {
        (cookie.get("domain"), cookie.get("name")) for cookie in wps_login_cookies(context)
    }
    missing = [
        cookie
        for cookie in cookies
        if (cookie.get("domain"), cookie.get("name")) not in present
    ]
    if not missing:
        return 0
    try:
        context.add_cookies(missing)
        restored = len(missing)
    except Exception:
        # One cookie the browser refuses must not block the rest of the session.
        restored = 0
        for cookie in missing:
            try:
                context.add_cookies([cookie])
                restored += 1
            except Exception:
                continue
    if restored:
        reload_wps_pages(context)
    return restored


def _cookie_matches_url(cookie: dict[str, Any], url: urllib.parse.ParseResult) -> bool:
    if cookie.get("secure") and url.scheme != "https":
        return False
    domain = cookie["domain"].lower()
    host = url.hostname or ""
    if host != domain.removeprefix(".") and not (domain.startswith(".") and host.endswith(domain)):
        return False
    path = cookie.get("path") or "/"
    if not isinstance(path, str):
        return False
    prefix = path if path.endswith("/") else path + "/"
    return url.path == path or url.path.startswith(prefix)


class _NoWpsRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # The status endpoint must answer directly. Never trust a redirect destination.
        return None


def check_wps_login_status_http(log=lambda _message: None) -> WpsLoginStatus:
    """Verify saved WPS cookies directly via HTTP without launching a browser."""
    if not WPS_AUTH_STATE_PATH.is_file():
        return WpsLoginStatus("logged_out", "本机尚未登录，请点击“登录 WPS”。")
    cookies = load_wps_auth_cookies()
    if not cookies:
        return WpsLoginStatus("logged_out", "未登录或登录已失效，请点击“登录 WPS”。")
    parsed = urllib.parse.urlparse(WPS_LOGIN_STATUS_URL)
    host = parsed.hostname or ""
    matched = [
        cookie for cookie in cookies
        if _cookie_matches_url(cookie, parsed)
    ]
    if not matched:
        return WpsLoginStatus("logged_out", "未登录或登录已失效，请点击“登录 WPS”。")
    cookie_header = "; ".join(f"{cookie['name']}={cookie['value']}" for cookie in matched)
    request = urllib.request.Request(
        WPS_LOGIN_STATUS_URL,
        headers={
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0",
        },
        method="GET",
    )
    request.add_unredirected_header("Cookie", cookie_header)
    handlers = [_NoWpsRedirect()]
    if host in {"127.0.0.1", "localhost", "::1"}:
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    status_code = 0
    raw_body = b""
    try:
        with opener.open(request, timeout=10) as response:
            status_code = int(getattr(response, "status", 200))
            raw_body = response.read()
    except urllib.error.HTTPError as exc:
        with exc:
            status_code = int(exc.code)
            if 300 <= status_code < 400:
                return WpsLoginStatus("unknown", "WPS 登录接口发生跳转，请检查网络后刷新登录状态。")
            try:
                raw_body = exc.read()
            except OSError:
                raw_body = b""
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return WpsLoginStatus("unknown", "暂时无法确认，请检查网络后刷新登录状态。")
    try:
        data = json.loads(raw_body.decode("utf-8")) if raw_body else None
    except (UnicodeDecodeError, ValueError):
        data = None
    status = _parse_wps_login_payload(status_code, data)
    if status.state == "logged_in":
        cleanup_legacy_wps_artifacts(log)
    return status


def check_wps_login_status(browser_mode: str, cdp_url: str, log) -> WpsLoginStatus:
    if browser_mode != "cdp":
        return check_wps_login_status_http(log)
    sync_playwright = _browser_symbol("sync_playwright")
    if sync_playwright is None:
        raise RuntimeError("缺少浏览器自动化组件，请先运行工具箱初始化程序。")
    with sync_playwright() as playwright:
        browser, context, close_context = open_browser_context(
            playwright, browser_mode, cdp_url, log, for_login_check=True
        )
        try:
            status = read_wps_login_status(context)
            if status.state == "logged_in":
                save_wps_auth_state(context, log)
        finally:
            close_browser_session(browser, context, close_context)
    return status


def wps_playwright_proxy(target_url: str | None = None) -> dict[str, str] | None:
    return playwright_proxy_from_env(target_url)


def close_browser_session(browser, context, close_context: bool) -> None:
    if not close_context:
        return
    try:
        if context is not None:
            context.close()
    finally:
        if browser is not None:
            browser.close()


def login_wps(
    log=lambda _message: None,
    initial_url: str = "https://www.kdocs.cn/latest",
    timeout_seconds: float = WPS_LOGIN_TIMEOUT_SECONDS,
    poll_interval: float = 1.0,
) -> WpsLoginStatus:
    """Open a clean system browser window for WPS login, auto-poll, save cookies, and close."""
    sync_playwright = _browser_symbol("sync_playwright")
    if sync_playwright is None:
        raise RuntimeError("缺少浏览器自动化组件，请先运行工具箱初始化程序。")
    with sync_playwright() as playwright:
        browser = launch_playwright_browser(
            playwright, headless=False, proxy=wps_playwright_proxy(initial_url)
        )
        context = browser.new_context(viewport={"width": 1280, "height": 860})
        try:
            # An explicit login must allow switching accounts. Only background
            # sessions restore the previous account from disk.
            page = context.new_page()
            page.goto(initial_url, wait_until="domcontentloaded", timeout=30000)
            log(
                "已打开系统浏览器登录窗口，请在窗口中完成 WPS 登录；"
                "登录成功后将自动保存状态并关闭窗口（最长等待 5 分钟）。"
            )
            deadline = time_module.monotonic() + max(float(timeout_seconds), 1.0)
            while True:
                checkpoint()
                if not browser.is_connected() or not context.pages:
                    return WpsLoginStatus("logged_out", "登录窗口已关闭，尚未完成 WPS 登录。")
                try:
                    status = read_wps_login_status(context)
                except Exception:
                    status = WpsLoginStatus("unknown", "暂时无法确认，请稍后刷新登录状态。")
                if status.state == "logged_in":
                    if _persist_wps_auth_state(context, log) == "failed":
                        return WpsLoginStatus(
                            "unknown", "WPS 登录状态未能保存，请检查数据目录权限和可用空间后重新登录。"
                        )
                    log("检测到 WPS 登录成功，已保存登录状态并正在关闭登录窗口。")
                    return status
                remaining = deadline - time_module.monotonic()
                if remaining <= 0:
                    return WpsLoginStatus(
                        "logged_out",
                        "等待 WPS 登录超时，请重新点击“打开登录窗口”完成登录。",
                    )
                sleep_for = min(poll_interval, remaining)
                step_end = time_module.monotonic() + sleep_for
                while time_module.monotonic() < step_end:
                    checkpoint()
                    if not browser.is_connected() or not context.pages:
                        return WpsLoginStatus("logged_out", "登录窗口已关闭，尚未完成 WPS 登录。")
                    time_module.sleep(min(0.2, max(0.0, step_end - time_module.monotonic())))
        finally:
            close_browser_session(browser, context, True)


def normalize_cell_value(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time):
        return value.isoformat()
    return value


def normalize_for_compare(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    text = str(value).strip()
    if text.lower() in {"none", "null"}:
        return ""
    return text


def values_equivalent(expected: Any, actual: Any) -> bool:
    expected_value = normalize_for_compare(expected)
    actual_value = normalize_for_compare(actual)
    if isinstance(expected_value, bool) or isinstance(actual_value, bool):
        return expected_value is actual_value
    if expected_value == actual_value:
        return True
    try:
        expected_number = float(expected_value)
        actual_number = float(actual_value)
        return abs(expected_number - actual_number) <= 1e-9
    except (TypeError, ValueError):
        return False


def target_rect(start_cell: str, rows: int, cols: int) -> tuple[int, int, int, int]:
    start_row, start_col = parse_start_cell(start_cell)
    return start_row, start_col, start_row + rows - 1, start_col + cols - 1


def rect_from_cells(start_cell: str, end_cell: str) -> tuple[int, int, int, int]:
    start_row, start_col = parse_start_cell(start_cell)
    end_row, end_col = parse_start_cell(end_cell)
    if end_row < start_row or end_col < start_col:
        raise ValueError(f"结束单元格不能位于起始单元格的上方或左侧：{start_cell} → {end_cell}")
    return start_row, start_col, end_row, end_col


def rects_overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    a_r1, a_c1, a_r2, a_c2 = a
    b_r1, b_c1, b_r2, b_c2 = b
    return not (a_r2 < b_r1 or b_r2 < a_r1 or a_c2 < b_c1 or b_c2 < a_c1)


class WpsConfigError(RuntimeError):
    pass


def _read_config(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise
    except UnicodeError:
        raise WpsConfigError(f"WPS 配置编码无效：{path}") from None
    except OSError as exc:
        raise WpsConfigError(f"WPS 配置无法读取：{path}（{exc.strerror or exc}）") from exc

    try:
        config = json.loads(raw)
        _validate_config(config)
    except (ValueError, TypeError, AttributeError):
        raise WpsConfigError(f"WPS 配置格式损坏：{path}") from None
    return config


def _validate_config(config: Any) -> None:
    if not isinstance(config, dict):
        raise ValueError("配置必须是 JSON 对象")
    for field in ("configs", "mappings"):
        if field not in config:
            continue
        records = config[field]
        if not isinstance(records, list) or any(not isinstance(row, dict) for row in records):
            raise ValueError(f"无效的 {field} 列表")
    for document in config.get("configs", []):
        regions = document.get("regions", [])
        if not isinstance(regions, list) or any(not isinstance(row, dict) for row in regions):
            raise ValueError("无效的区域列表")
    if "configs" not in config and config.get("mappings"):
        legacy_documents(config)


def load_config() -> dict[str, Any]:
    try:
        return _read_config(CONFIG_PATH)
    except FileNotFoundError:
        try:
            return _read_config(DEFAULT_CONFIG_PATH)
        except FileNotFoundError:
            return {}


def save_config(data: dict[str, Any]) -> None:
    try:
        _read_config(CONFIG_PATH)
    except FileNotFoundError:
        pass
    try:
        _validate_config(data)
        write_private_json(CONFIG_PATH, data)
    except (ValueError, TypeError, AttributeError):
        raise WpsConfigError("WPS 配置格式无效，未保存") from None
    except OSError as exc:
        raise WpsConfigError(f"WPS 配置无法保存：{CONFIG_PATH}（{exc.strerror or exc}）") from exc


def update_recent_urls(urls: list[str], url: str) -> list[str]:
    normalized = url.strip()
    if not normalized:
        return urls[:MAX_RECENT_URLS]
    result = [normalized]
    for item in urls:
        item = item.strip()
        if item and item != normalized and item not in result:
            result.append(item)
        if len(result) >= MAX_RECENT_URLS:
            break
    return result


def load_excel_workbook(workbook_path: Path, **kwargs):
    """Open an OOXML workbook with a useful error for partial/corrupt files."""
    # Desktop reads run in the existing business worker. Loading the WPS form
    # itself must not load Excel's optional native numerical dependencies.
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise RuntimeError("缺少表格读取组件，请运行工具箱初始化程序。") from exc
    if workbook_path.suffix.lower() in {".xlsx", ".xlsm", ".xltx", ".xltm"}:
        try:
            is_zip = zipfile.is_zipfile(workbook_path)
        except OSError as exc:
            raise OSError(f"无法读取表格文件：{workbook_path}") from exc
        if not is_zip:
            try:
                with workbook_path.open("rb") as source:
                    starts_as_zip = source.read(4).startswith(b"PK")
            except OSError:
                starts_as_zip = False
            if starts_as_zip:
                reason = (
                    "表格文件尚未生成完整。"
                    "请重新生成汇总表后再选择。"
                )
            else:
                reason = (
                    "所选文件的内容与表格格式不符。"
                    "请用表格软件打开，另存为 .xlsx 文件后重试。"
                )
            raise ValueError(f"{reason}\n\n文件：{workbook_path}")
    try:
        return load_workbook(workbook_path, **kwargs)
    except zipfile.BadZipFile as exc:
        raise ValueError(
            "表格文件不完整或已损坏，请重新生成后再试。"
            f"\n\n文件：{workbook_path}"
        ) from exc


def read_excel_range(workbook_path: Path, sheet_name: str, source_range: str) -> tuple[list[list[Any]], int, int]:
    return read_excel_ranges(workbook_path, [(sheet_name, source_range)])[0]


_WORKSHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_NATIVE_REGION_MIN_XML_BYTES = 256 * 1024


def _check_formula_cache(element, sheet_name: str) -> None:
    cached = element.find(f"{{{_WORKSHEET_NS}}}v")
    if cached is None or (cached.text is None and element.get("t") != "str"):
        _raise_missing_formula_cache(sheet_name, element.attrib["r"])


def _raise_missing_formula_cache(sheet_name: str, coordinate: str) -> None:
    raise ValueError(
        f"来源公式缺少计算结果：{sheet_name}!{coordinate}。"
        "请先用 Excel/WPS 重新计算并保存来源工作簿，再执行写入。"
    )


def validate_formula_caches(workbook, sheet_name, regions) -> None:
    """Inspect requested cells in the same archive, before blanks become values.

    An explicit string cache may legitimately be empty (e.g. =IF(...,"",...)).
    Missing numeric caches must never clear a populated online destination.
    """
    from xml.etree.ElementTree import iterparse
    from openpyxl.utils.cell import coordinate_to_tuple

    namespace = f"{{{_WORKSHEET_NS}}}"
    last_row = max(bounds[3] for _, bounds in regions)
    sheet = workbook[sheet_name]
    with workbook._archive.open(sheet._worksheet_path) as source:
        for _, element in iterparse(source, events=("end",)):
            if element.tag == namespace + "c" and element.find(namespace + "f") is not None:
                coordinate = element.attrib["r"]
                row, column = coordinate_to_tuple(coordinate)
                if any(left <= column <= right and top <= row <= bottom
                       for _, (left, top, right, bottom) in regions):
                    _check_formula_cache(element, sheet_name)
            elif element.tag == namespace + "row":
                row = int(element.get("r", "0"))
                element.clear()
                if row >= last_row:
                    break


def _clean_hourly_energy_tail(value: Any) -> Any:
    if isinstance(value, float) and math.isfinite(value):
        rounded = round(value, 1)
        # Keep genuine higher precision. Accept only a couple of floating-point steps.
        if abs(value - rounded) <= 2 * math.ulp(value):
            return rounded
    return value


def _is_hourly_energy_summary(path: Path, sheet_name: str) -> bool:
    return sheet_name == "汇总" and path.name.startswith("上网电量汇总_")


def _workbook_stat_version(stat):
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _read_native_regions(path, archive, grouped, members, binary, version, shared_strings, date_1904):
    from bisect import bisect_right
    from openpyxl.utils.cell import get_column_letter
    from openpyxl.utils.datetime import from_ISO8601
    from shared.native.excel import call

    source = archive.fp
    if version != _workbook_stat_version(os.fstat(source.fileno())):
        raise OSError(f"读取期间来源工作簿已变化，请重试：{path}")

    sheets = []
    for sheet_name, regions in grouped.items():
        bounds = [bounds for _, bounds in regions]
        extra = [(1, 1, 1, max(item[3] for item in bounds))] if _is_hourly_energy_summary(path, sheet_name) else []
        sheets.append({"member": members[sheet_name], "ranges": bounds, "extra_ranges": extra})
    try:
        response = call(binary, "wps_ranges", path, payload=dict(
            sheets=sheets, shared_strings=shared_strings, date_1904=date_1904))
        selections = response["sheets"] if response.get("decoded") is True else None
        if selections is not None and len(selections) != len(sheets):
            raise ValueError("WPS 区域读取返回的工作表数量不匹配")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        selections = None
    if (version != _workbook_stat_version(os.fstat(source.fileno()))
            or version != _workbook_stat_version(path.stat())):
        raise OSError(f"读取期间来源工作簿已变化，请重试：{path}")
    if selections is None:
        return None

    results = [None] * sum(map(len, grouped.values()))
    for (sheet_name, regions), selection in zip(grouped.items(), selections, strict=True):
        last_row = selection["last_row"]
        if selection["missing"] is not None:
            row, column = selection["missing"]
            _raise_missing_formula_cache(sheet_name, f"{get_column_letter(column)}{row}")
        energy_summary = _is_hourly_energy_summary(path, sheet_name)
        values = {}
        for row, column, value in selection["cells"]:
            if isinstance(value, dict):
                if "duration_ms" in value:
                    value = timedelta(milliseconds=value["duration_ms"])
                elif "iso_date" in value:
                    value = from_ISO8601(value["iso_date"])
                else:
                    value = int(value["integer"])
            values[row, column] = value
        title_rows = sorted(
            row for (row, col), value in values.items()
            if col == 1 and value == "清远 实际上网电量（万千瓦时）"
        ) if energy_summary else []
        for index, (left, top, right, bottom) in regions:
            rows = []
            for row in range(top, min(bottom, last_row) + 1):
                cells = [values.get((row, col)) for col in range(left, right + 1)]
                title_index = bisect_right(title_rows, row) - 1
                if title_index >= 0 and 2 <= row - title_rows[title_index] <= 25:
                    cells = [_clean_hourly_energy_tail(value) for value in cells]
                rows.append([normalize_cell_value(value) for value in cells])
            results[index] = (rows, bottom - top + 1, right - left + 1)
    return results


_LEGACY_NODE_PRICE_RANGES = {
    ("全省汇总", "A2:CR2"): ("日前节点电价汇总", "B2:CS2"),
    ("全省汇总", "A4:CR4"): ("实时节点电价汇总", "B3:CS3"),
    ("海风汇总", "A2:CR2"): ("日前节点电价汇总", "B8:CS8"),
    ("海风汇总", "A4:CR4"): ("实时节点电价汇总", "B9:CS9"),
}
_SPLIT_TO_LEGACY_NODE_PRICE_RANGES = {
    target: source for source, target in _LEGACY_NODE_PRICE_RANGES.items()
}
_NODE_PRICE_COMPAT_SHEETS = {
    "全省汇总",
    "海风汇总",
    "节点电价汇总",
    "日前节点电价汇总",
    "实时节点电价汇总",
}
_DAYAHEAD_NODE_PRICE_ROWS = {2, 4, 6, 8, 10, 12}
_REALTIME_NODE_PRICE_ROWS = {3, 5, 7, 9, 11, 13}


def _resolve_node_price_requests(
    workbook_path: Path, requests: list[tuple[str, str]]
) -> list[tuple[str, str]]:
    if not any(sheet_name in _NODE_PRICE_COMPAT_SHEETS for sheet_name, _ in requests):
        return requests
    sheets = set(read_excel_sheet_names(workbook_path))
    from openpyxl.utils import range_boundaries

    resolved: list[tuple[str, str]] = []
    for request in requests:
        sheet_name, source_range = request
        if sheet_name in sheets:
            resolved.append(request)
            continue
        if request in _LEGACY_NODE_PRICE_RANGES:
            split_sheet, target_range = _LEGACY_NODE_PRICE_RANGES[request]
            if split_sheet in sheets:
                resolved.append((split_sheet, target_range))
            elif "节点电价汇总" in sheets:
                resolved.append(("节点电价汇总", target_range))
            else:
                resolved.append(request)
            continue
        if sheet_name in {"日前节点电价汇总", "实时节点电价汇总"}:
            if "节点电价汇总" in sheets:
                resolved.append(("节点电价汇总", source_range))
            elif request in _SPLIT_TO_LEGACY_NODE_PRICE_RANGES:
                legacy_sheet, legacy_range = _SPLIT_TO_LEGACY_NODE_PRICE_RANGES[request]
                resolved.append((legacy_sheet, legacy_range) if legacy_sheet in sheets else request)
            else:
                resolved.append(request)
            continue
        if sheet_name == "节点电价汇总":
            _, top, _, bottom = range_boundaries(source_range)
            if top == bottom:
                if top in _DAYAHEAD_NODE_PRICE_ROWS and "日前节点电价汇总" in sheets:
                    resolved.append(("日前节点电价汇总", source_range))
                    continue
                if top in _REALTIME_NODE_PRICE_ROWS and "实时节点电价汇总" in sheets:
                    resolved.append(("实时节点电价汇总", source_range))
                    continue
        resolved.append(request)
    return resolved


def read_excel_ranges(
    workbook_path: Path, requests: list[tuple[str, str]]
) -> list[tuple[list[list[Any]], int, int]]:
    """Read local ranges and validate their formula caches before preparing writes."""
    if not workbook_path.exists():
        raise FileNotFoundError(f"找不到表格文件：{workbook_path}")
    if not requests:
        return []
    requests = _resolve_node_price_requests(workbook_path, requests)

    from shared.native.excel import backend_mode, native_binary

    mode = backend_mode()
    binary = native_binary() if mode != "python" else None
    from openpyxl.utils import range_boundaries
    grouped: dict[str, list[tuple[int, tuple[int, int, int, int]]]] = {}
    for index, (sheet_name, source_range) in enumerate(requests):
        grouped.setdefault(sheet_name, []).append((index, range_boundaries(source_range)))

    if binary is not None:
        native = _try_native_workbook(workbook_path, grouped, binary, force=mode == "rust")
        if native is not None:
            return native
    wb = load_excel_workbook(workbook_path, data_only=True, read_only=True)
    try:
        for sheet_name in grouped:
            if sheet_name not in wb.sheetnames:
                raise ValueError(f"找不到来源工作表：{sheet_name}")

        results: list[tuple[list[list[Any]], int, int] | None] = [None] * len(requests)
        for sheet_name, regions in grouped.items():
            validate_formula_caches(wb, sheet_name, regions)
            first_row = min(bounds[1] for _, bounds in regions)
            last_row = max(bounds[3] for _, bounds in regions)
            first_col = min(bounds[0] for _, bounds in regions)
            last_col = max(bounds[2] for _, bounds in regions)
            # Older hourly exports may already contain binary rounding tails.
            # Locate the Qingyuan block by its title, even if its rows shift.
            energy_summary = _is_hourly_energy_summary(workbook_path, sheet_name)
            scan_row, scan_col = (1, 1) if energy_summary else (first_row, first_col)
            qingyuan_title_row = -25
            collected: dict[int, list[list[Any]]] = {index: [] for index, _ in regions}
            for row_number, row in enumerate(
                wb[sheet_name].iter_rows(
                    min_row=scan_row,
                    max_row=last_row,
                    min_col=scan_col,
                    max_col=last_col,
                    values_only=True,
                ),
                start=scan_row,
            ):
                if energy_summary and row[0] == "清远 实际上网电量（万千瓦时）":
                    qingyuan_title_row = row_number
                in_qingyuan = 2 <= row_number - qingyuan_title_row <= 25
                for index, (min_col, min_row, max_col, max_row) in regions:
                    if min_row <= row_number <= max_row:
                        cells = row[min_col - scan_col : max_col - scan_col + 1]
                        if in_qingyuan:
                            cells = [_clean_hourly_energy_tail(cell) for cell in cells]
                        collected[index].append([normalize_cell_value(cell) for cell in cells])
            for index, (min_col, min_row, max_col, max_row) in regions:
                results[index] = (
                    collected[index],
                    max_row - min_row + 1,
                    max_col - min_col + 1,
                )
        if any(result is None for result in results):
            raise RuntimeError("未能完整读取来源区域，请检查表格文件后重试。")
        return [result for result in results if result is not None]
    finally:
        wb.close()


def _try_native_workbook(path, grouped, binary, *, force):
    from openpyxl.reader.excel import ExcelReader, SHARED_STRINGS
    from openpyxl.utils.datetime import MAC_EPOCH

    version = _workbook_stat_version(path.stat())
    try:
        reader = ExcelReader(path, data_only=True, read_only=True, keep_links=False)
    except (ValueError, OSError, zipfile.BadZipFile):
        return None
    try:
        try:
            reader.read_manifest()
            reader.read_workbook()
            members = {sheet.name: link.target for sheet, link in reader.parser.find_sheets()
                       if link.Type.endswith("/worksheet")}
            if not grouped.keys() <= members.keys():
                return None
            if not force and sum(reader.archive.getinfo(members[name]).file_size for name in grouped
                                 ) < _NATIVE_REGION_MIN_XML_BYTES:
                return None
            strings_part = reader.package.find(SHARED_STRINGS)
            shared_strings = strings_part.PartName.lstrip("/") if strings_part is not None else None
        except (ValueError, OSError, KeyError, IndexError):
            return None
        return _read_native_regions(path, reader.archive, grouped, members, binary, version,
                                    shared_strings, reader.wb.epoch == MAC_EPOCH)
    finally:
        reader.archive.close()


def read_excel_sheet_names(workbook_path: Path) -> list[str]:
    """Read only OOXML metadata, without loading cells, styles or shared strings."""
    from xml.etree import ElementTree

    workbook_path = Path(workbook_path)
    if workbook_path.suffix.lower() not in {".xlsx", ".xlsm", ".xltx", ".xltm"}:
        raise ValueError("请选择 .xlsx 格式的表格文件；旧版 .xls 请先另存为 .xlsx。")
    try:
        with zipfile.ZipFile(workbook_path) as archive:
            def metadata(name):
                # Even an invalid metadata part must not allocate unlimited RAM.
                if archive.getinfo(name).file_size > 16 * 1024 * 1024:
                    raise ValueError("表格目录信息过大，请用表格软件重新另存为 .xlsx 后重试。")
                return ElementTree.fromstring(archive.read(name))

            manifest = metadata("[Content_Types].xml")
            workbook_types = {
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
                "application/vnd.ms-excel.sheet.macroEnabled.main+xml",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.template.main+xml",
                "application/vnd.ms-excel.template.macroEnabled.main+xml",
            }
            part = next((item.get("PartName", "").lstrip("/") for item in manifest
                         if item.get("ContentType") in workbook_types), None)
            if not part:
                raise ValueError("所选文件不包含有效的 Excel 工作簿。")
            book = metadata(part)
            ns = book.tag.rsplit("}", 1)[0] + "}" if "}" in book.tag else ""
            return [sheet.attrib["name"] for sheet in book.findall(f"{ns}sheets/{ns}sheet")]
    except zipfile.BadZipFile as exc:
        with workbook_path.open("rb") as source:
            partial = source.read(4).startswith(b"PK")
        reason = "表格文件尚未生成完整，请重新生成后再选择。" if partial else "表格文件不完整或格式不符，请另存为 .xlsx 后重试。"
        raise ValueError(reason) from exc
    except (KeyError, ElementTree.ParseError) as exc:
        raise ValueError("表格目录不完整或已损坏，请重新生成或另存为 .xlsx 后重试。") from exc


def prepare_mappings(
    mappings: list[MappingRow],
    browser_mode: str = "managed_cdp",
    cdp_url: str = "http://127.0.0.1:9222",
    log=None,
) -> list[PreparedMapping]:
    if not mappings:
        raise ValueError("尚未配置写入区域。")

    source_specs: list[tuple[int, MappingRow, str, Path | None, str, str, int, int]] = []
    excel_groups: dict[Path, list[tuple[int, str, str]]] = {}
    target_rects: dict[tuple[str, str], list[tuple[int, tuple[int, int, int, int], str]]] = {}
    log = log or (lambda _message: None)
    for idx, mapping in enumerate(mappings, start=1):
        source_type = mapping.source_type or "excel"
        workbook_path = None
        if source_type == "excel":
            workbook_path_text = mapping.local_file.strip()
            if not workbook_path_text:
                raise ValueError(f"第 {idx} 个写入区域未选择本地文件。")
            workbook_path = Path(workbook_path_text).expanduser()
        elif source_type == "kdocs":
            if not mapping.source_url.strip():
                raise ValueError(f"第 {idx} 个写入区域未填写来源表格链接。")
        else:
            raise ValueError(f"第 {idx} 个写入区域的数据来源类型无法识别：{source_type}")
        if not all(
            [
                mapping.kdocs_url,
                mapping.source_sheet,
                mapping.source_start,
                mapping.source_end,
                mapping.target_sheet,
                mapping.target_start,
                mapping.target_end,
            ]
        ):
            raise ValueError(f"第 {idx} 个写入区域的信息未填完整。")
        source_range = range_from_cells(mapping.source_start, mapping.source_end)
        target_range = range_from_cells(mapping.target_start, mapping.target_end)
        source_rows, source_cols = range_shape(mapping.source_start, mapping.source_end)
        target_rows, target_cols = range_shape(mapping.target_start, mapping.target_end)
        if (source_rows, source_cols) != (target_rows, target_cols):
            raise ValueError(
                f"第 {idx} 个写入区域大小不一致：来源为 {source_rows} 行 {source_cols} 列，"
                f"目标为 {target_rows} 行 {target_cols} 列。"
            )
        rect = rect_from_cells(mapping.target_start, mapping.target_end)
        target_key = (mapping.kdocs_url, mapping.target_sheet)
        for other_idx, other_rect, other_range in target_rects.get(target_key, []):
            if rects_overlap(rect, other_rect):
                raise ValueError(
                    f"目标表格 {mapping.kdocs_url} 的工作表“{mapping.target_sheet}”存在重叠区域："
                    f"第 {other_idx} 个区域 {other_range} 与第 {idx} 个区域 {target_range}。"
                )
        target_rects.setdefault(target_key, []).append((idx, rect, target_range))
        source_specs.append(
            (idx, mapping, source_type, workbook_path, source_range, target_range, source_rows, source_cols)
        )
        if workbook_path is not None:
            excel_groups.setdefault(workbook_path, []).append((idx, mapping.source_sheet, source_range))

    excel_values: dict[int, tuple[list[list[Any]], int, int]] = {}
    for workbook_path, requests in excel_groups.items():
        checkpoint()
        results = read_excel_ranges(
            workbook_path, [(sheet_name, source_range) for _, sheet_name, source_range in requests]
        )
        for (idx, _, _), result in zip(requests, results):
            excel_values[idx] = result

    online_specs = [spec for spec in source_specs if spec[2] != "excel"]
    online_values = {}
    if online_specs:
        checkpoint()
        results = read_online_ranges(
            [(mapping.source_url, mapping.source_sheet, source_range, rows, cols)
             for _, mapping, _, _, source_range, _, rows, cols in online_specs],
            browser_mode, cdp_url, log,
        )
        online_values = {spec[0]: values for spec, values in zip(online_specs, results)}

    prepared: list[PreparedMapping] = []
    for idx, mapping, source_type, workbook_path, source_range, target_range, source_rows, source_cols in source_specs:
        if source_type == "excel":
            values, rows, cols = excel_values[idx]
            source_label = str(workbook_path)
        else:
            values = online_values[idx]
            rows, cols = source_rows, source_cols
            source_label = mapping.source_url
        prepared.append(
            PreparedMapping(
                index=idx,
                kdocs_url=mapping.kdocs_url,
                workbook_path=source_label,
                source_sheet=mapping.source_sheet,
                source_range=source_range,
                target_sheet=mapping.target_sheet,
                target_start=mapping.target_start,
                target_range=target_range,
                rows=rows,
                cols=cols,
                values=values,
            )
        )
    return prepared


def coerce_wps_matrix(raw: Any, rows: int, cols: int) -> list[list[Any]]:
    if rows == 1 and cols == 1:
        if isinstance(raw, list):
            if raw and isinstance(raw[0], list):
                return [[raw[0][0] if raw[0] else ""]]
            return [[raw[0] if raw else ""]]
        return [[raw]]
    if isinstance(raw, list):
        if rows == 1 and (not raw or not isinstance(raw[0], list)):
            return [raw]
        matrix = []
        for row in raw:
            matrix.append(row if isinstance(row, list) else [row])
        return matrix
    return [[raw]]


def compare_matrix(expected: list[list[Any]], actual_raw: Any, rows: int, cols: int) -> list[str]:
    actual = coerce_wps_matrix(actual_raw, rows, cols)
    mismatches: list[str] = []
    for r in range(rows):
        for c in range(cols):
            raw_expected = expected[r][c] if r < len(expected) and c < len(expected[r]) else ""
            raw_actual = actual[r][c] if r < len(actual) and c < len(actual[r]) else ""
            if not values_equivalent(raw_expected, raw_actual):
                cell = f"区域内第 {r + 1} 行第 {c + 1} 列"
                expected_value = normalize_for_compare(raw_expected)
                actual_value = normalize_for_compare(raw_actual)
                mismatches.append(f"{cell}：来源值 {expected_value!r}，回读值 {actual_value!r}")
                if len(mismatches) >= 20:
                    return mismatches
    return mismatches


def _complete_readback(value: Any, rows: int, cols: int) -> bool:
    cell_types = (str, bool, int, float, type(None))
    if not isinstance(value, list):
        return rows == cols == 1 and isinstance(value, cell_types)
    if len(value) == rows and all(isinstance(row, list) and len(row) == cols for row in value):
        return all(isinstance(cell, cell_types) for row in value for cell in row)
    return (rows == 1 and len(value) == cols or cols == 1 and len(value) == rows) and all(
        isinstance(cell, cell_types) for cell in value
    )


def _verify_write_result(group: list[PreparedMapping], result: Any, overwrite: bool) -> tuple[list[str], list[str], int]:
    if not isinstance(result, dict) or result.get("saved") is not True:
        return ["WPS 未确认保存成功"], [], 0
    entries = result.get("results")
    if not isinstance(entries, list):
        return ["WPS 未返回区域回读结果"], [], 0

    requested = {item.index: item for item in group}
    by_index: dict[int, list[dict[str, Any]]] = {index: [] for index in requested}
    errors, warnings = [], []
    for entry in entries:
        index = entry.get("index") if isinstance(entry, dict) else None
        if type(index) is not int or index not in requested:
            errors.append("WPS 返回了未知区域编号")
        else:
            by_index[index].append(entry)

    confirmed = 0
    for item in group:
        matches = by_index[item.index]
        target = f"第 {item.index} 个区域 {item.target_sheet}!{item.target_range}"
        if not matches:
            errors.append(f"{target} 缺少回读结果")
            continue
        if len(matches) != 1:
            errors.append(f"{target} 的回读结果重复")
            continue
        entry = matches[0]
        if "value" not in entry or not _complete_readback(entry["value"], item.rows, item.cols):
            errors.append(f"{target} 缺少完整回读值")
            continue
        expected = item.values
        if not overwrite:
            expected = entry.get("expected")
            if not isinstance(expected, list) or len(expected) != item.rows or any(
                not isinstance(row, list) or len(row) != item.cols for row in expected
            ):
                errors.append(f"{target} 缺少完整预期值")
                continue
        mismatches = compare_matrix(expected, entry["value"], item.rows, item.cols)
        if mismatches:
            locations = "、".join(detail.split("：", 1)[0] for detail in mismatches)
            errors.append(f"{target} 回读不一致（{locations}）")
            continue
        confirmed += 1
        if entry.get("skipped"):
            warnings.append(f"第 {item.index} 个区域已跳过 {entry['skipped']} 个非空单元格。")
    return errors, warnings, confirmed


def run_prepared_writes(
    prepared: list[PreparedMapping], log, *, browser_mode: str, cdp_url: str, overwrite: bool = True,
    on_target_state=None,
) -> list[str]:
    if not prepared:
        raise ValueError("所选配置没有写入区域")
    if len({item.index for item in prepared}) != len(prepared):
        raise ValueError("写入区域编号重复")

    groups: dict[str, list[PreparedMapping]] = {}
    for item in prepared:
        groups.setdefault(item.kdocs_url, []).append(item)

    confirmed = 0
    warnings = []
    for document, (url, group) in enumerate(groups.items(), start=1):
        checkpoint()
        failure = f"第 {document} 份目标表格未能完成核对"
        if on_target_state is not None:
            on_target_state(url, "unknown")
        try:
            result = write_to_wps(url, group, log, browser_mode=browser_mode, cdp_url=cdp_url, overwrite=overwrite)
        except TaskCancelled:
            raise
        except Exception as exc:
            raise RuntimeError(f"{failure}。已确认 {confirmed}/{len(prepared)} 个区域。{exc}") from exc
        errors, group_warnings, count = _verify_write_result(group, result, overwrite)
        confirmed += count
        for warning in group_warnings:
            log(warning)
        warnings.extend(group_warnings)
        if errors:
            raise RuntimeError(f"{failure}。已确认 {confirmed}/{len(prepared)} 个区域。{'；'.join(errors)}")
        if on_target_state is not None:
            on_target_state(url, "verified")
        log(f"第 {document}/{len(groups)} 份目标表格已保存，{count} 个区域回读核对一致。")
    return warnings


def wait_for_wps_ready(page, log, timeout_seconds: int) -> dict[str, Any]:
    deadline = time_module.monotonic() + timeout_seconds
    last_state: dict[str, Any] = {"ready": False, "url": "", "title": ""}
    last_log_second = 0
    readiness_script = """
    async () => {
      const api = window.WPSOpenApi;
      if (typeof api?.EtApplication !== "function") {
        return {
          ready: false,
          url: location.href,
          title: document.title,
          hasWPSOpenApi: !!api
        };
      }

      const bounded = (value, milliseconds = 750) => Promise.race([
        Promise.resolve(value),
        new Promise(resolve => setTimeout(() => resolve(false), milliseconds))
      ]);
      let app;
      let applicationReady = false;
      let documentReady = false;
      try {
        app = api.EtApplication();
        applicationReady = Boolean(await bounded(app.Ready));
      } catch (_error) {}
      if (!applicationReady && api.documentReadyPromise) {
        try {
          documentReady = Boolean(await bounded(
            Promise.resolve(api.documentReadyPromise).then(() => true)
          ));
        } catch (_error) {}
      }
      return {
        ready: !!app && typeof app.Worksheets === "function"
          && (applicationReady || documentReady) && window.WPSOpenApi === api,
        url: location.href,
        title: document.title,
        hasSave: typeof api.save === "function"
      };
    }
    """
    while time_module.monotonic() < deadline:
        checkpoint()
        try:
            state = page.evaluate(readiness_script)
            last_state = state
            if state.get("ready"):
                return state
        except Exception as exc:
            last_state = {"ready": False, "url": page.url, "title": "", "error": str(exc)}

        remaining = int(deadline - time_module.monotonic())
        elapsed_bucket = timeout_seconds - remaining
        if elapsed_bucket // 15 > last_log_second // 15:
            last_log_second = elapsed_bucket
            log(f"仍在等待表格加载，当前页面：{page.url}")
        page.wait_for_timeout(1000)
    return last_state


WPS_APPLICATION_GUARD = """
  const api = window.WPSOpenApi;
  if (typeof api?.EtApplication !== "function") {
    throw new Error("WPS_API_NOT_READY: 操作前表格连接已变化");
  }
  const app = api.EtApplication();
  if (!app || typeof app.Worksheets !== "function") {
    throw new Error("WPS_API_NOT_READY: 表格尚未就绪");
  }
"""


def evaluate_wps_operation(page, script: str, payload: Any, log, timeout_seconds: int, *, may_write: bool = False):
    """Recheck readiness after navigation, including the gap before evaluate."""
    first_error: Exception | None = None
    for attempt in range(1, 4):
        ready = wait_for_wps_ready(
            page, log, timeout_seconds=timeout_seconds if attempt == 1 else 60
        )
        if not ready.get("ready"):
            message = (
                "表格加载超时。"
                "请点击“登录 WPS”，确认已登录且能访问该表格后重试。"
                f"当前页面：{ready.get('title')} {ready.get('url')}"
            )
            if first_error is not None:
                message += f" 首次操作失败原因：{first_error}"
            raise RuntimeError(message) from first_error
        checkpoint()
        try:
            return page.evaluate(bounded_wps_script(script, timeout_seconds), payload)
        except Exception as exc:
            if "WPS_OPERATION_TIMEOUT:" in str(exc):
                if may_write:
                    raise RuntimeError(
                        f"WPS 写入、保存或回读超时：{str(exc).splitlines()[0]}。"
                        "部分数据可能已经写入，结果待核对；未自动重试。请先打开目标表格核对后再操作。"
                    ) from exc
                raise RuntimeError(f"WPS 读取超时：{str(exc).splitlines()[0]}。请检查网络及表格状态后重试。") from exc
            if may_write and "WPS_API_NOT_READY:" not in str(exc):
                raise RuntimeError(
                    f"WPS 写入中断：{exc}。部分数据可能已经写入，结果待核对；未自动重试。"
                ) from exc
            # The guard runs before any cell assignment. Do not retry arbitrary
            # TypeErrors or API errors that may have occurred during a write.
            if not any(marker in str(exc) for marker in (
                "WPS_API_NOT_READY:", "Execution context was destroyed"
            )) and "navigation" not in str(exc).lower():
                raise
            if first_error is None:
                first_error = exc
            if attempt == 3:
                raise RuntimeError(
                    f"重试 3 次后仍无法操作表格。首次失败原因：{first_error}"
                ) from exc
            log(f"表格连接已变化，等待恢复后重试（第 {attempt + 1}/3 次）。")
            page.wait_for_timeout(1500)


def browser_has_page(browser, url: str) -> bool:
    target_key = url.rstrip("/").split("/")[-1]
    return any(
        target_key and target_key in page.url
        for context in browser.contexts
        for page in context.pages
    )


def ensure_background_cdp_target(browser, cdp_url: str, url: str) -> bool:
    if browser_has_page(browser, url):
        return False
    session = browser.new_browser_cdp_session()
    session.send("Target.createTarget", {"url": url, "background": True})
    target_key = url.rstrip("/").split("/")[-1]
    deadline = time_module.monotonic() + 10
    while time_module.monotonic() < deadline:
        _base_url, targets = cdp_page_targets(cdp_url)
        if any(
            target.get("type") == "page"
            and target_key
            and target_key in str(target.get("url") or "")
            for target in targets
        ):
            return True
        time_module.sleep(0.05)
    raise RuntimeError("已创建后台表格页面，但加载超时，请重试。")


def find_or_open_page(context, url: str):
    target_key = url.rstrip("/").split("/")[-1]
    for page in context.pages:
        if target_key and target_key in page.url:
            return page
    for page in context.pages:
        if "kdocs.cn" in page.url:
            page.goto(url, wait_until="commit", timeout=20000)
            return page
    page = next(
        (
            candidate
            for candidate in context.pages
            if candidate.url in {"", "about:blank", "chrome://newtab/"}
        ),
        None,
    )
    if page is None:
        page = context.pages[0] if context.pages else context.new_page()
    page.goto(url, wait_until="commit", timeout=20000)
    return page


def cdp_candidates(cdp_url: str) -> list[str]:
    raw = cdp_url.strip() or "http://localhost:9222"
    candidates = [raw]
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme in {"http", "https"} and parsed.port:
        for host in ("localhost", "[::1]", "127.0.0.1"):
            netloc = f"{host}:{parsed.port}"
            candidate = urllib.parse.urlunparse((parsed.scheme, netloc, parsed.path, "", "", ""))
            if candidate not in candidates:
                candidates.append(candidate)
    return candidates


def resolve_cdp_endpoint(cdp_url: str) -> str:
    if cdp_url.startswith("ws://") or cdp_url.startswith("wss://"):
        return cdp_url
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    errors: list[str] = []
    for candidate in cdp_candidates(cdp_url):
        version_url = candidate.rstrip("/") + "/json/version"
        try:
            with opener.open(version_url, timeout=5) as response:
                data = json.loads(response.read().decode("utf-8"))
            ws_url = data.get("webSocketDebuggerUrl")
            if ws_url:
                return ws_url
            errors.append(f"{version_url}：浏览器未返回连接地址")
        except Exception as exc:
            errors.append(f"{version_url}: {exc}")
    raise RuntimeError("无法获取浏览器连接地址。" + " | ".join(errors))


def cdp_page_targets(
    cdp_url: str, timeout: float = 0.5
) -> tuple[str | None, list[dict[str, Any]]]:
    if cdp_url.startswith("ws://") or cdp_url.startswith("wss://"):
        return None, []
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for candidate in cdp_candidates(cdp_url):
        try:
            with opener.open(candidate.rstrip("/") + "/json/list", timeout=timeout) as response:
                data = json.loads(response.read().decode("utf-8"))
            if isinstance(data, list):
                return candidate.rstrip("/"), [item for item in data if isinstance(item, dict)]
        except Exception:
            continue
    return None, []


def open_browser_context(
    playwright,
    browser_mode: str,
    cdp_url: str,
    log,
    initial_url: str | None = None,
    *,
    for_login_check: bool = False,
):
    if browser_mode == "managed_cdp":
        log("正在启动轻量后台浏览器…")
        browser = launch_playwright_browser(
            playwright, headless=True, proxy=wps_playwright_proxy(initial_url)
        )
        context = browser.new_context(viewport={"width": 1400, "height": 900})
        restore_wps_auth_state(context)
        return browser, context, True

    if browser_mode == "cdp":
        log(f"正在连接已打开的浏览器：{cdp_url}")
        endpoint = resolve_cdp_endpoint(cdp_url)
        log("正在连接浏览器并检查表格页面…")
        browser = playwright.chromium.connect_over_cdp(
            endpoint, timeout=CDP_CONNECT_TIMEOUT_MS
        )
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        if initial_url and ensure_background_cdp_target(browser, cdp_url, initial_url):
            # Playwright discovers background targets that existed when the CDP
            # connection was established. Reconnect once after creating it.
            browser = playwright.chromium.connect_over_cdp(
                endpoint, timeout=CDP_CONNECT_TIMEOUT_MS
            )
            context = browser.contexts[0] if browser.contexts else browser.new_context()
        return browser, context, False

    raise ValueError(
        f"无法识别的浏览器连接方式：{browser_mode}。请选择“内置轻量模式”或“连接已打开的浏览器”。"
    )


def write_to_wps(
    url: str,
    prepared: list[PreparedMapping],
    log,
    browser_mode: str = "managed_cdp",
    cdp_url: str = "http://127.0.0.1:9222",
    overwrite: bool = True,
) -> dict[str, Any]:
    sync_playwright = _browser_symbol("sync_playwright")
    if sync_playwright is None:
        raise RuntimeError("缺少浏览器自动化组件，请运行初始化脚本 setup_windows.ps1。")

    payload = [
        {
            "index": item.index,
            "targetSheet": item.target_sheet,
            "targetRange": item.target_range,
            "rows": item.rows,
            "cols": item.cols,
            "values": item.values,
            "overwrite": overwrite,
        }
        for item in prepared
    ]

    with sync_playwright() as p:
        try:
            browser, context, close_context = open_browser_context(
                p, browser_mode, cdp_url, log, initial_url=url
            )
        except Exception as exc:
            if browser_mode == "cdp":
                raise RuntimeError(
                    "无法连接已打开的浏览器，请使用独立的用户资料目录和远程调试端口启动，"
                    "并在该窗口登录金山文档。"
                ) from exc
            raise
        try:
            log(f"正在打开目标表格：{url}")
            page = find_or_open_page(context, url)

            log("正在等待表格加载；如提示未登录，请先点击“打开登录窗口”完成登录。")
            def report_progress(message):
                prefix = "TOOLBOX_WPS_PROGRESS="
                if message.type == "info" and message.text.startswith(prefix):
                    log(message.text[len(prefix):])

            page.on("console", report_progress)
            writer_script = "async (payload) => {" + WPS_APPLICATION_GUARD + """
              if (typeof api.save !== "function") {
                throw new Error("WPS_API_NOT_READY: 表格保存功能尚未就绪");
              }
              // WPS treats scalar numbers as percentage points in percentage
              // cells. A 1x1 matrix preserves the raw value, just like a batch.
              // Online sources can also return numeric cells as strings.
              const singleCellValue = value => {
                const numeric = typeof value === 'number' ||
                  (typeof value === 'string' && value.trim() !== '' && Number.isFinite(Number(value)));
                return numeric ? [[value]] : value;
              };
              const results = [];
              for (const item of payload) {
                progress('正在处理第 ' + item.index + ' 个区域：' + item.targetSheet + '!' + item.targetRange);
                const sheet = app.Worksheets(item.targetSheet);
                const range = sheet.Range(item.targetRange);
                let expected = item.values;
                let skipped = 0;
                if (item.overwrite) {
                  checkActive();
                  range.Value = item.rows === 1 && item.cols === 1 ? singleCellValue(item.values[0][0]) : item.values;
                } else {
                  expected = item.values.map(row => row.slice());
                  const start = item.targetRange.split(":")[0].replace(/[$]/g, "");
                  const [, letters, rowNumber] = /^([A-Z]+)([0-9]+)$/i.exec(start);
                  let startCol = 0;
                  for (const letter of letters.toUpperCase()) startCol = startCol * 26 + letter.charCodeAt(0) - 64;
                  const columnName = (number) => {
                    let name = "";
                    while (number > 0) {
                      number--;
                      name = String.fromCharCode(65 + number % 26) + name;
                      number = Math.floor(number / 26);
                    }
                    return name;
                  };
                  // Read values once for the whole region when the SDK returns
                  // a complete matrix. Never infer missing cells to be empty.
                  const existing = await waitFor(range.Value, '读取第 ' + item.index + ' 个区域的已有值：' + item.targetRange);
                  let existingValues = null;
                  if (Array.isArray(existing) && existing.length === item.rows &&
                      existing.every(row => Array.isArray(row) && row.length === item.cols)) {
                    existingValues = existing;
                  } else if (Array.isArray(existing) && existing.every(value => !Array.isArray(value))) {
                    if (item.rows === 1 && existing.length === item.cols) existingValues = [existing];
                    else if (item.cols === 1 && existing.length === item.rows) existingValues = existing.map(value => [value]);
                  } else if (item.rows === 1 && item.cols === 1 && !Array.isArray(existing)) {
                    existingValues = [[existing]];
                  }
                  const pendingWrites = [];
                  for (let r = 0; r < item.rows; r++) {
                    for (let c = 0; c < item.cols; c++) {
                      const address = columnName(startCol + c) + (Number(rowNumber) + r);
                      const cell = sheet.Range(address);
                      const cellLabel = '第 ' + item.index + ' 个区域 ' + item.targetSheet + '!' + address;
                      const current = existingValues ? existingValues[r][c] :
                        await waitFor(cell.Value, '读取' + cellLabel + '的已有值');
                      // A non-empty value already proves this cell must be
                      // preserved. Some SDK Formula getters stall even here.
                      if (current !== null && current !== undefined && current !== "") {
                        expected[r][c] = current;
                        skipped++;
                        continue;
                      }
                      const formula = await waitFor(cell.Formula, '读取' + cellLabel + '的公式');
                      if (typeof formula === "string" && formula.startsWith("=")) {
                        expected[r][c] = current;
                        skipped++;
                      } else {
                        pendingWrites.push({cell, value: item.values[r][c]});
                      }
                    }
                  }
                  // Finish checking this region before changing its cells, so
                  // a later Formula read cannot leave half the region written.
                  progress('第 ' + item.index + ' 个区域检查完成：跳过 ' + skipped + ' 格，写入 ' + pendingWrites.length + ' 格');
                  for (const {cell, value} of pendingWrites) {
                    checkActive();
                    cell.Value = singleCellValue(value);
                  }
                }
                results.push({
                  index: item.index,
                  targetSheet: item.targetSheet,
                  targetRange: item.targetRange,
                  rows: item.rows,
                  cols: item.cols,
                  expected, skipped
                });
              }
              checkActive();
              const saved = await waitFor(api.save(), '正在等待 WPS 保存完成');
              if (saved === false) {
                throw new Error('WPS 未确认保存成功');
              }
              for (const result of results) {
                const sheet = app.Worksheets(result.targetSheet);
                const range = sheet.Range(result.targetRange);
                const value = await waitFor(range.Value, '正在回读第 ' + result.index + ' 个区域的值');
                if (value !== undefined) result.value = value;
                result.value2 = await waitFor(range.Value2, '正在回读第 ' + result.index + ' 个区域的原始值');
                result.text = await waitFor(range.Text, '正在回读第 ' + result.index + ' 个区域的显示文本');
              }
              return { saved: true, results };
            }
            """
            log(f"正在写入 {len(payload)} 个区域…")
            try:
                checkpoint()
                return evaluate_wps_operation(
                    page, writer_script, payload, log, WPS_OPERATION_TIMEOUT_SECONDS, may_write=True
                )
            finally:
                page.remove_listener("console", report_progress)
        finally:
            close_browser_session(browser, context, close_context)


def read_online_document_info(url: str, browser_mode: str, cdp_url: str, log) -> dict[str, Any]:
    sync_playwright = _browser_symbol("sync_playwright")
    if sync_playwright is None:
        raise RuntimeError("缺少浏览器自动化组件，请运行初始化脚本 setup_windows.ps1。")

    started_at = time_module.monotonic()
    log("正在读取表格名称和工作表列表…")
    with sync_playwright() as p:
        browser, context, close_context = open_browser_context(
            p, browser_mode, cdp_url, log, initial_url=url
        )
        try:
            page = find_or_open_page(context, url)
            log(
                f"已打开表格，用时 {time_module.monotonic() - started_at:.1f} 秒；"
                "正在等待表格就绪…"
            )
            script = "async () => {" + WPS_APPLICATION_GUARD + """
              const count = await waitFor(app.Worksheets.Count, '读取工作表数量');
              const sheets = [];
              for (let i = 1; i <= Number(count); i++) {
                const ws = app.Worksheets(i);
                sheets.push(await waitFor(ws.Name, '读取第 ' + i + ' 个工作表名称'));
              }
              return {title: document.title, sheets};
            }
            """
            info = evaluate_wps_operation(page, script, None, log, 45)
            sheets = info["sheets"]
            title = info["title"] or page.title()
            log(
                f"表格信息读取完成，用时 {time_module.monotonic() - started_at:.1f} 秒，"
                f"共 {len(sheets)} 个工作表。"
            )
            return {"title": title, "sheets": sheets}
        finally:
            close_browser_session(browser, context, close_context)


def read_online_sheet_names(url: str, browser_mode: str, cdp_url: str, log) -> list[str]:
    return read_online_document_info(url, browser_mode, cdp_url, log)["sheets"]


def read_online_range_values(
    url: str,
    sheet_name: str,
    range_text: str,
    rows: int,
    cols: int,
    browser_mode: str,
    cdp_url: str,
    log,
) -> list[list[Any]]:
    return read_online_ranges(
        [(url, sheet_name, range_text, rows, cols)], browser_mode, cdp_url, log
    )[0]


def read_online_ranges(
    requests: list[tuple[str, str, str, int, int]],
    browser_mode: str,
    cdp_url: str,
    log,
) -> list[list[list[Any]]]:
    """Read source regions in order using one connection and browser context."""
    if not requests:
        return []
    sync_playwright = _browser_symbol("sync_playwright")
    if sync_playwright is None:
        raise RuntimeError("缺少浏览器自动化组件，请运行初始化脚本 setup_windows.ps1。")

    with sync_playwright() as p:
        browser, context, close_context = open_browser_context(
            p, browser_mode, cdp_url, log, initial_url=requests[0][0]
        )
        try:
            script = "async (payload) => {" + WPS_APPLICATION_GUARD + """
              const {sheetName, rangeText} = payload;
              const sheet = await waitFor(app.Worksheets(sheetName), '读取来源工作表');
              const range = await waitFor(sheet.Range(rangeText), '读取来源区域');
              return await waitFor(range.Value, '读取来源区域的值');
            }
            """
            results = []
            for url, sheet_name, range_text, rows, cols in requests:
                checkpoint()
                page = find_or_open_page(context, url)
                raw = evaluate_wps_operation(
                    page, script, {"sheetName": sheet_name, "rangeText": range_text}, log, 120
                )
                matrix = coerce_wps_matrix(raw, rows, cols)
                results.append([[normalize_cell_value(cell) for cell in row] for row in matrix])
            return results
        finally:
            close_browser_session(browser, context, close_context)
