"""Managed online fetch worker for Power Adjust Assistant (功率调整助手).

100% reuses the toolbox's unified Qingneng DPAPI credentials (`toolbox_credentials`),
Playwright session helper (`toolbox_auth_loader`), and automatic station discovery
for 归湖 / 鮀莲 / 海风. Uses lightweight Playwright `APIRequestContext` (falling back
to headless Chromium only if login requires page navigation) and fetches batched
`TRADE_API` clearing windows only. Always enforces standard system CA TLS verification
and never accepts or persists ad-hoc credentials.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
from functools import partial
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from typing import Any, Callable, Iterable, NamedTuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from toolbox_auth_loader import load_login_module
from toolbox_auth_requests import AuthenticatedContext, session_expired
from toolbox_cancellation import TaskCancelled, checkpoint
from toolbox_credentials import CredentialStore, prepare_browser_session, write_private_json
from toolbox_dates import parse_date_input
from toolbox_platform import directory_lock
from toolbox_redaction import redact
from toolbox_storage import data_path

BASE_URL = "https://xhxt.chng.com.cn"
APP_URL = f"{BASE_URL}/gdfire/PrivateDataManageCE/SpotBasicInfoSubmit"
TRADE_API = f"{BASE_URL}/gdfire/api/data/spot/trade/unit"
READ_CONCURRENCY = 3

STATION_KEYS: tuple[str, ...] = ("归湖", "鮀莲", "海风")


class StationSpec(NamedTuple):
    key: str
    tenant_keywords: tuple[str, ...]
    unit_keywords: tuple[str, ...]


STATION_SPECS: tuple[StationSpec, ...] = (
    StationSpec("归湖", ("潮州潮安",), ("华归", "归湖")),
    StationSpec("鮀莲", ("汕头金平",), ("鮀莲",)),
    StationSpec("海风", ("华能广东汕头海上风电有限责任公司",), ("广澳海风",)),
)
STATION_SPEC_MAP: dict[str, StationSpec] = {spec.key: spec for spec in STATION_SPECS}


def canonical_station(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    if "归湖" in s or "华归" in s:
        return "归湖"
    if "鮀莲" in s:
        return "鮀莲"
    if "海风" in s or "广澳海风" in s:
        return "海风"
    return s


def normalize_stations(stations: Iterable[str] | None) -> list[str]:
    if stations is None:
        return list(STATION_KEYS)
    result: list[str] = []
    for raw in stations:
        canon = canonical_station(raw)
        if not canon:
            continue
        if canon not in STATION_SPEC_MAP:
            raise ValueError(f"不支持的抓取场站：{raw}（仅支持归湖、鮀莲、海风）")
        if canon not in result:
            result.append(canon)
    if not result:
        raise ValueError("请至少选择一个抓取场站（归湖、鮀莲、海风）")
    return result


def _normalize_name(value: Any) -> str:
    text = str(value or "").strip().lower()
    for token in (" ", "\t", "\r", "\n", "（", "）", "(", ")", "-", "_", "·"):
        text = text.replace(token, "")
    return text


def _num(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, str) and v.strip() in ("", "-"):
        return None
    try:
        f = float(v)
        if f != f or f in (float("inf"), float("-inf")):
            return None
        return f
    except (ValueError, TypeError):
        return None


def _points24(raw: Any, *, scale: float = 1.0) -> list[float | None] | None:
    if not isinstance(raw, list) or len(raw) != 24:
        return None
    vals = [_num(v) for v in raw]
    if all(v is None for v in vals):
        return None
    return [v * scale if v is not None else None for v in vals]


def resolve_tenant(companies: Iterable[dict[str, Any]], spec: StationSpec) -> dict[str, Any]:
    rows = [row for row in companies if row.get("tenantId") and row.get("name")]
    matches = [
        row
        for row in rows
        if all(_normalize_name(kw) in _normalize_name(row.get("name")) for kw in spec.tenant_keywords)
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        names = "、".join(str(r.get("name")) for r in matches)
        raise RuntimeError(f"{spec.key} 匹配到多个公司：{names}")
    available = "、".join(str(r.get("name")) for r in rows) or "无"
    raise RuntimeError(
        f"未找到 {spec.key} 对应公司（关键词：{'/'.join(spec.tenant_keywords)}）。"
        f"当前账号可见公司：{available}"
    )


def resolve_unit(units: Iterable[dict[str, Any]], spec: StationSpec, auth: Any) -> dict[str, Any]:
    rows = [row for row in units if row.get("id") and auth.unit_display_name(row)]
    preferred = [
        row
        for row in rows
        if any(_normalize_name(kw) in _normalize_name(auth.unit_display_name(row)) for kw in spec.unit_keywords)
    ]
    if len(preferred) == 1:
        return preferred[0]
    if len(preferred) > 1:
        names = "、".join(auth.unit_display_name(r) for r in preferred)
        raise RuntimeError(f"{spec.key} 匹配到多个场站：{names}")
    renewable = [row for row in rows if auth.is_renewable_unit(row)]
    if len(renewable) == 1:
        return renewable[0]
    available = "、".join(auth.unit_display_name(r) for r in rows) or "无"
    raise RuntimeError(
        f"未找到 {spec.key} 对应场站（关键词：{'/'.join(spec.unit_keywords)}）。"
        f"当前公司可见场站：{available}"
    )


def parse_trade_days(
    payload: dict[str, Any],
    *,
    unit_id: str,
    expected_dates: set[dt.date],
    data_type: int,
) -> dict[str, dict[str, list[float | None]]]:
    """Parse TRADE_API response into `{iso_date: {"g": [...], "r": [...]}}` (type 1) or `{"s": [...]}` (type 2).

    Note: `g` keeps the raw API unit (万kWh) because the Rust calculation engine and
    revenue exporter multiply `g * 10.0` to obtain MWh.
    """
    data = payload.get("data") or {}
    rows = data.get("unitDateList", []) if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return {}
    out: dict[str, dict[str, list[float | None]]] = {}
    for row in rows:
        if not isinstance(row, dict) or str(row.get("unitId")) != unit_id:
            continue
        raw_date = row.get("date")
        if not raw_date:
            continue
        try:
            day = parse_date_input(str(raw_date).split(" ")[0].split("T")[0])
        except ValueError:
            continue
        if day not in expected_dates:
            continue
        if str(row.get("dataType", data_type)) != str(data_type):
            continue
        dk = day.isoformat()
        bucket = out.setdefault(dk, {})
        if data_type == 1:
            g_vals = _points24(row.get("electricity"))
            r_vals = _points24(row.get("acPrice"))
            if g_vals is not None:
                bucket["g"] = g_vals
            if r_vals is not None:
                bucket["r"] = r_vals
        else:
            s_vals = _points24(row.get("acPrice"))
            if s_vals is not None:
                bucket["s"] = s_vals
    return out


def _get_companies_with_retry(auth, context, log):
    """Retry only a timed-out, read-only tenant lookup within this login session."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    for attempt in range(1, 4):
        checkpoint()
        try:
            return auth.get_companies(context)
        except PlaywrightTimeoutError:
            checkpoint()
            if attempt == 3:
                raise RuntimeError("清能登录后读取公司列表连续 3 次超时，请检查网络或稍后重试。") from None
            log(f"清能公司列表读取超时，{attempt * 2} 秒后重试（第 {attempt + 1}/3 次）")
            time.sleep(attempt * 2)


def _fetch_days(start: dt.date, end: dt.date, dates: Iterable[str] | None) -> list[dt.date]:
    if start > end:
        raise ValueError("结束日期不能早于开始日期")
    if dates is None:
        return [start + dt.timedelta(days=i) for i in range((end - start).days + 1)]
    days = sorted({parse_date_input(day) for day in dates})
    if not days or days[0] < start or days[-1] > end:
        raise ValueError("补抓日期必须在开始和结束日期之间，且至少选择一天")
    return days


def _trade_windows(days: list[dt.date]) -> Iterable[tuple[dt.date, dt.date]]:
    first = last = days[0]
    for day in days[1:]:
        if (day - last).days != 1 or (day - first).days >= 31:
            yield first, last
            first = day
        last = day
    yield first, last


class _SerialReadRequired(RuntimeError):
    pass


class _ReadJob(NamedTuple):
    kind: str
    label: str
    day: str
    read: Callable[[Any], Any]


class _StationReadRequest:
    def __init__(self, request):
        self._request = request

    def get(self, *args, **kwargs):
        response = self._request.get(*args, **kwargs)
        if session_expired(response):
            response.dispose()
            raise _SerialReadRequired()
        return response


def _station_read_worker(queue, open_request):
    # Each worker owns its Playwright transport. The login browser stays on the caller's thread.
    with ExitStack() as stack:
        try:
            context = stack.enter_context(open_request())
        except Exception:
            context = None
        while (item := queue.get()) is not None:
            job, result = item
            try:
                checkpoint()
                if context is None:
                    raise _SerialReadRequired()
                result.set_result(job.read(context))
            except Exception as exc:
                result.set_exception(exc)


def _station_reads(context, auth, jobs, handle, log, *, parallel):
    from playwright.sync_api import sync_playwright

    def finish(job, future=None):
        try:
            try:
                data = job.read(context) if future is None else future.result()
            except _SerialReadRequired:
                # Use the original authenticated context to refresh and restore its current company.
                checkpoint()
                data = job.read(context)
        except TaskCancelled:
            raise
        except Exception as exc:
            handle(job, None, exc)
        else:
            handle(job, data, None)

    if not parallel:
        for job in jobs:
            checkpoint()
            finish(job)
        return

    storage_state = context.storage_state()
    proxy = auth.playwright_proxy()

    @contextmanager
    def open_request():
        with sync_playwright() as playwright:
            request = playwright.request.new_context(storage_state=storage_state, proxy=proxy)
            try:
                yield SimpleNamespace(request=_StationReadRequest(request))
            finally:
                request.dispose()

    queue = Queue()
    with ThreadPoolExecutor(max_workers=READ_CONCURRENCY) as pool:
        workers = [pool.submit(_station_read_worker, queue, open_request) for _ in range(READ_CONCURRENCY)]
        try:
            for i in range(0, len(jobs), READ_CONCURRENCY):
                checkpoint()
                if not parallel:
                    for job in jobs[i:]:
                        checkpoint()
                        finish(job)
                    break
                batch = [(job, Future()) for job in jobs[i:i + READ_CONCURRENCY]]
                for item in batch:
                    queue.put(item)
                # Drain before a serial retry, so refreshing the login cannot overlap other reads.
                wait([future for _, future in batch])
                checkpoint()
                if any(isinstance(future.exception(), _SerialReadRequired) for _, future in batch):
                    log("  并发会话不可用，剩余请求改用登录会话串行读取。")
                    parallel = False
                for job, future in batch:
                    finish(job, future)
        finally:
            for _ in workers:
                queue.put(None)
        for worker in workers:
            worker.result()


class _BrowserRequired(RuntimeError):
    pass


class _RequestContext:
    """Lightweight Playwright APIRequestContext adapter that skips Chromium startup."""

    def __init__(self, playwright, *, proxy: dict[str, str] | None = None) -> None:
        self._playwright = playwright
        self._proxy = proxy
        self._qingneng_headless = True
        self.request: Any = None

    def _new_request(self, storage_state: dict[str, Any] | None):
        kwargs: dict[str, Any] = {}
        if storage_state is not None:
            kwargs["storage_state"] = storage_state
        if self._proxy is not None:
            kwargs["proxy"] = self._proxy
        return self._playwright.request.new_context(**kwargs)

    def init_request(self, storage_state: dict[str, Any] | None) -> None:
        self.request = self._new_request(storage_state)

    def clear_cookies(self) -> None:
        if self.request is None:
            return
        old = self.request
        self.request = self._new_request(None)
        old.dispose()

    def storage_state(self) -> dict[str, Any]:
        return self.request.storage_state()

    def new_page(self):
        raise _BrowserRequired("登录流程需要页面会话初始化")

    def close(self) -> None:
        if self.request is not None:
            req, self.request = self.request, None
            req.dispose()


def _load_saved_storage_state(auth_state_path: Path, log: Callable[[str], None]) -> dict[str, Any] | None:
    if not auth_state_path.is_file():
        return None
    try:
        state = json.loads(auth_state_path.read_text(encoding="utf-8"))
    except Exception as exc:
        log(f"读取 auth_state.json 失败，将忽略：{exc}")
        return None
    if not isinstance(state, dict):
        return None
    cookies = state.get("cookies")
    if not isinstance(cookies, list) or not cookies:
        return None
    origins = state.get("origins")
    return {"cookies": cookies, "origins": origins if isinstance(origins, list) else []}


def _open_request_context(playwright, auth, log: Callable[[str], None]):
    raw = _RequestContext(playwright, proxy=auth.playwright_proxy())
    try:
        changed = prepare_browser_session(raw, auth.AUTH_STATE_PATH)
        state = None if changed else _load_saved_storage_state(auth.AUTH_STATE_PATH, log)
        raw.init_request(state)
    except BaseException:
        raw.close()
        raise
    return AuthenticatedContext(raw, auth)


@contextmanager
def _session_context(playwright, auth, config, log: Callable[[str], None]):
    context = _open_request_context(playwright, auth, log)
    try:
        try:
            auth.ensure_login(context, config)
        except _BrowserRequired:
            context.close()
            log("接口登录需要页面会话初始化，正在切换至无头浏览器...")
            context = auth.launch_context(playwright, headless=True)
            auth.ensure_login(context, config)
        yield context
        auth.save_auth_state(context)
    finally:
        context.close()


def _read_trade(auth, station, unit_id, data_type, label, start, end, context):
    payload = auth.request_json_with_retry(
        context, "get", TRADE_API, f"读取{station}{label}",
        params={"dataType": data_type, "startDate": start.isoformat(),
                "endDate": end.isoformat(), "unitIds": unit_id},
    )
    return parse_trade_days(payload, unit_id=unit_id, expected_dates=set(_fetch_days(start, end, None)),
                            data_type=data_type)


def collect_stations_data(
    workspace: Path,
    start_d: dt.date,
    end_d: dt.date,
    selected_stations: list[str],
    *,
    username: str,
    password: str,
    log: Callable[[str], None],
    fetch_dates: Iterable[str] | None = None,
) -> tuple[dict[str, dict[str, dict[str, Any]]], list[dict[str, Any]], list[str]]:
    """Collect 24-hour day-ahead/real-time clearing price and energy series for the selected stations."""
    from playwright.sync_api import sync_playwright

    pa_dir = workspace / "功率调整助手"
    auth = load_login_module(
        workspace,
        module_name="power_adjust_auth",
        state_dir=pa_dir,
        config_path=pa_dir / "config.json",
        app_url=APP_URL,
    )
    config = auth.Config(username=username, password=password)

    ordered_days = _fetch_days(start_d, end_d, fetch_dates)
    trade_windows = list(_trade_windows(ordered_days))

    fetched: dict[str, dict[str, dict[str, Any]]] = {}
    summary_stations: list[dict[str, Any]] = []

    with auth.AuthStateLock():
        with sync_playwright() as playwright:
            with _session_context(playwright, auth, config, log) as context:
                companies = _get_companies_with_retry(auth, context, log)
                for idx, station in enumerate(selected_stations, 1):
                    checkpoint()
                    spec = STATION_SPEC_MAP[station]
                    st_summary: dict[str, Any] = {"station": station}
                    try:
                        tenant = resolve_tenant(companies, spec)
                        tenant_id = str(tenant["tenantId"])
                        auth.switch_company(context, tenant_id)
                        unit = resolve_unit(auth.get_units(context), spec, auth)
                        unit_id = str(unit["id"])
                        unit_name = auth.unit_display_name(unit)
                        st_summary["tenant"] = str(tenant.get("name") or "")
                        st_summary["unit"] = unit_name
                        log(f"[{idx}/{len(selected_stations)}] {station}：{tenant['name']} / {unit_name}")
                    except Exception as exc:
                        err = f"自动发现场站失败：{redact(str(exc))}"
                        st_summary["error"] = err
                        summary_stations.append(st_summary)
                        log(f"  ⚠ {station}：{err}")
                        continue

                    day_series: dict[str, dict[str, list[float | None]]] = {
                        d.isoformat(): {} for d in ordered_days
                    }

                    jobs = []
                    for data_type, label in ((1, "日前出清"), (2, "实时出清")):
                        for first, last in trade_windows:
                            jobs.append(_ReadJob(
                                "trade", f"{label}（{first.isoformat()}~{last.isoformat()}）", "",
                                partial(_read_trade, auth, station, unit_id, data_type, label, first, last),
                            ))

                    def handle(job, data, error):
                        if error is not None:
                            log(f"  ⚠ {station} {job.label}读取失败：{redact(str(error))}")
                        else:
                            for dk, fields in data.items():
                                day_series[dk].update(fields)

                    started = time.perf_counter()
                    _station_reads(context, auth, jobs, handle, log, parallel=len(jobs) > 4)
                    log(f"  {station}：读取 {len(ordered_days)} 天（{len(jobs)} 次接口），耗时 {time.perf_counter() - started:.1f} 秒")

                    rev_days: dict[str, dict[str, dict[str, float | None]]] = {}
                    for dk, fields in sorted(day_series.items()):
                        if not fields:
                            continue
                        hours_obj: dict[str, dict[str, float | None]] = {}
                        for h in range(24):
                            rec = {
                                k: fields[k][h] if k in fields else None
                                for k in ("g", "r", "s", "af", "ag", "online")
                            }
                            if any(v is not None for v in rec.values()):
                                hours_obj[str(h)] = rec
                        if hours_obj:
                            rev_days[dk] = hours_obj

                    fetched[station] = {"revenue": rev_days, "output": {}}
                    st_summary["revenue_days"] = len(rev_days)
                    st_summary["output_days"] = 0
                    log(f"  ✓ {station}：日前/实时电价 {len(rev_days)} 天")
                    summary_stations.append(st_summary)

    return fetched, summary_stations, []


def _data_dir(workspace: Path) -> Path:
    return data_path(workspace / "功率调整助手")


def _load_pa_config(workspace: Path) -> dict[str, Any]:
    path = _data_dir(workspace) / "config.json"
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("imports", []), list):
        raise ValueError("功率调整助手配置异常，已停止更新。")
    return raw


def _merge_hours(target: dict, source: dict) -> None:
    """Merge by day, hour and field. Missing readings never erase earlier data."""
    for key in ("revenue", "output"):
        for day, hours in source.get(key, {}).items():
            dest = target[key].setdefault(day, {})
            for hour, value in hours.items():
                if value is None:
                    continue
                if key == "revenue":
                    dest.setdefault(hour, {}).update({k: v for k, v in value.items() if v is not None})
                else:
                    dest[hour] = value


_FIELDS = ("r", "s", "g", "af", "ag", "online")


def _station_rows(payload):
    revenue, output = payload["revenue"], payload["output"]
    for day in sorted(set(revenue) | set(output)):
        for hour in range(24):
            rec = dict(revenue.get(day, {}).get(str(hour), {}))
            if rec.get("online") is None:
                rec["online"] = output.get(day, {}).get(str(hour))
            yield day, hour, [rec.get(key) for key in _FIELDS]


def _write_station_book(dest, station, merged, registered):
    exe = Path(os.environ.get("TOOLBOX_SOURCE_SERVICE") or ROOT / "电力工具箱/bin/toolbox-service.exe")
    if not exe.is_file():
        raise FileNotFoundError("未找到原生服务，请先构建 toolbox-service.exe。")
    with tempfile.NamedTemporaryFile(dir=dest.parent, suffix=".xlsx", delete=False) as tmp:
        path = Path(tmp.name)
    try:
        request = {"station": station, "existing": str(dest) if registered else None,
                   "temp": str(path), "rows": list(_station_rows(merged))}
        result = subprocess.run(
            [str(exe), "--power-adjust-book"],
            input=json.dumps(request, ensure_ascii=False, allow_nan=False).encode("utf-8"),
            capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=120,
        )
        if result.returncode or not path.stat().st_size:
            raise ValueError(result.stderr.decode("utf-8", errors="replace").strip()
                             or "原生服务未生成数据表，请检查服务版本。")
        path.replace(dest)
    except PermissionError as exc:
        raise PermissionError("请保存并关闭 Excel/WPS 数据表后重试。") from exc
    finally:
        path.unlink(missing_ok=True)


def _store_station(udir: Path, imports: list, station: str, payload: dict, added: str) -> Path:
    """Fold active imports only, so removed data cannot reappear on the next fetch."""
    if station not in STATION_KEYS:
        raise ValueError("未知清能场站")
    dest = udir / f"fetchdata_{station}.xlsx"
    registered = False
    merged = {"company": station, "revenue": {}, "output": {}}
    keep = []
    for item in imports:
        if not (isinstance(item, dict) and item.get("type") == "fetch_data"
                and canonical_station(item.get("company")) == station):
            keep.append(item)
            continue
        rel = Path(item["path"])
        path = ((udir if len(rel.parts) == 1 else udir.parent) / rel).resolve()
        if not path.is_relative_to(udir.resolve()):
            raise ValueError("历史抓取文件路径异常，已停止合并。")
        if path == dest.resolve():
            registered = True
            continue
        if path.suffix.lower() != ".json":
            raise ValueError("历史抓取文件类型异常，已停止合并。")
        old = json.loads(path.read_text(encoding="utf-8"))
        if canonical_station(old.get("company")) != station:
            raise ValueError("历史抓取文件场站不匹配，已停止合并。")
        _merge_hours(merged, old)
    if dest.exists() and not registered:
        raise ValueError("同名 Excel 文件未登记，请先移走原文件以免覆盖。")
    _merge_hours(merged, payload)
    _write_station_book(dest, station, merged, registered)
    imports[:] = keep + [{"company": station, "type": "fetch_data",
                         "path": f"uploads/{dest.name}", "added": added}]
    return dest


def _save_pa_config(workspace: Path, cfg: dict[str, Any]) -> None:
    cleaned = json.loads(json.dumps(cfg, ensure_ascii=False))
    if isinstance(cleaned.get("fetch"), dict):
        for obsolete in ("username", "password", "password_dpapi", "units", "company_map", "unit_id", "ds_id"):
            cleaned["fetch"].pop(obsolete, None)
    write_private_json(_data_dir(workspace) / "config.json", cleaned)


def run_fetch(
    workspace: Path,
    start_date: str,
    end_date: str,
    *,
    stations: Iterable[str] | None = None,
    fetch_dates: Iterable[str] | None = None,
    log: Callable[[str], None] | None = None,
    collector: Callable[..., tuple[dict[str, dict[str, dict[str, Any]]], list[dict[str, Any]], list[str]]] | None = None,
) -> dict[str, Any]:
    emit = log or (lambda msg: print(redact(str(msg)), flush=True))

    start_d = parse_date_input(start_date)
    end_d = parse_date_input(end_date)
    selected_dates = _fetch_days(start_d, end_d, fetch_dates)
    selected_stations = normalize_stations(stations)

    saved = CredentialStore(workspace).load()
    username = str(saved.get("username") or "").strip()
    password = str(saved.get("password") or "")
    if not username or not password:
        raise ValueError("请先在工具箱「设置 → 清能账号」配置统一账号。")

    checkpoint()
    emit(
        f"已加载清能统一加密凭据，开始抓取 {'、'.join(selected_stations)}"
        f"（{start_d.isoformat()} 至 {end_d.isoformat()}，共 {len(selected_dates)} 天）…"
    )

    collect_fn = collector or collect_stations_data
    date_options = {"fetch_dates": [day.isoformat() for day in selected_dates]} if fetch_dates is not None else {}
    fetched, summary_stations, all_out_errors = collect_fn(
        workspace,
        start_d,
        end_d,
        selected_stations,
        username=username,
        password=password,
        log=emit,
        **date_options,
    )

    checkpoint()
    outputs: list[str] = []
    revenue_days: dict[str, int] = {}
    if fetched:
        udir = _data_dir(workspace) / "uploads"
        udir.mkdir(parents=True, exist_ok=True)
        with directory_lock(udir):
            cfg = _load_pa_config(workspace)
            imports = cfg.setdefault("imports", [])
            fetch_cfg = cfg.setdefault("fetch", {})
            if isinstance(fetch_cfg, dict):
                fetch_cfg["enabled"] = True
                fetch_cfg["stations"] = selected_stations
            added_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
            for raw_station, payload in fetched.items():
                station = canonical_station(raw_station) or raw_station
                rev_payload = payload.get("revenue") or {}
                out_payload = payload.get("output") or {}
                if not rev_payload and not out_payload:
                    continue
                revenue_days[station] = len(rev_payload)
                # Leave editable 24-hour blocks even for wholly missing days in a partial response.
                days = dict(rev_payload)
                for day in selected_dates:
                    days.setdefault(day.isoformat(), {})
                dest = _store_station(udir, imports, station, {**payload, "revenue": days}, added_str)
                outputs.append(str(dest))
                _save_pa_config(workspace, cfg)

        emit(f"已落盘 {len(outputs)} 份抓取数据并更新导入清单。")
    else:
        emit("本次抓取未返回有效数据。")

    warnings = (
        [f"上网电量部分日期抓取失败（共 {len(all_out_errors)} 天），已获取的电价数据仍可用于概率分析。"]
        if all_out_errors
        else []
    )
    return {
        "message": f"在线抓取完成：共写入 {len(outputs)} 份数据",
        "outputs": outputs,
        "warnings": warnings,
        "summary": {
            "stations": summary_stations,
            "revenue_days": revenue_days,
            "output_errors": all_out_errors,
        },
    }
