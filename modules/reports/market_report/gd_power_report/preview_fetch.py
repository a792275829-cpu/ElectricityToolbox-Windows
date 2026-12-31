"""Fault-tolerant preview fetching and dated snapshot caching for market-report."""
from __future__ import annotations

from datetime import date, datetime, timedelta
import json
from math import isfinite
import os
from pathlib import Path
import sys
import tempfile
import threading
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[4]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shared.auth.credentials import CredentialStore
from shared.native.domain import with_native_session

from gd_power_report.collector.market import (
    MarketFetchCancelled,
    collect_realtime_market_comparison,
)
from gd_power_report.company_clearing_xlsx import (
    parse_daily_report_workbook,
    parse_day_ahead_comparison_workbook,
)
from gd_power_report.config import AppConfig
from gd_power_report.workbook_reader import reuse_workbook_inputs


PREVIEW_CACHE_FILENAME = "preview_cache.json"

_CARD_FIELD_SPECS: tuple[tuple[str, str, str], ...] = (
    ("load", "统调负荷峰值", "统调实际负荷峰值"),
    ("aclass", "省内A类电源", "省内A类电源"),
    ("local", "地方电源出力", "地方电源出力"),
    ("west", "西电东送电力", "西电东送电力"),
    ("bclass", "B类竞价空间", "B类竞价空间"),
    ("maintenance", "检修容量", "检修容量"),
)

_ERROR_TOPIC_LABELS = {
    "realtime_load_comparison": "实时负荷",
    "market_board_status": "实时市场看板",
    "realtime_thermal_unit_count": "实时机组台数",
    "realtime_day_ahead_thermal_unit_count": "同日日前机组台数",
    "day_ahead_load_comparison": "日前负荷",
    "day_ahead_market_board": "日前市场看板",
    "thermal_unit_count_current": "当日日前机组台数",
    "thermal_unit_count_previous": "前一日日前机组台数",
    "market_realtime": "实时市场",
    "market_day_ahead": "日前市场",
    "thermal_unit_count": "日前机组台数",
}


def preview_cache_path(config: AppConfig) -> Path:
    return config.state_dir / PREVIEW_CACHE_FILENAME


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if isfinite(num) else None
    try:
        num = float(str(value).strip())
        return num if isfinite(num) else None
    except (TypeError, ValueError):
        return None


def _clean_number(value: Any, *, integer: bool = False) -> int | float | None:
    num = _finite_number(value)
    if num is None:
        return None
    if integer:
        rounded = int(round(num))
        return rounded if rounded >= 0 else None
    cleaned = round(num, 10)
    return 0.0 if cleaned == 0 else cleaned


def _sanitize_json(value: Any) -> Any:
    if isinstance(value, float):
        return value if isfinite(value) else None
    if isinstance(value, dict):
        return {k: _sanitize_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_json(item) for item in value]
    return value


def save_preview_cache(config: AppConfig, analysis_date: date, raw: dict[str, Any]) -> Path:
    target = preview_cache_path(config)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = _sanitize_json(
        {
            "version": 1,
            "report_date": analysis_date.isoformat(),
            "realtime_date": (analysis_date - timedelta(days=2)).isoformat(),
            "fetched_at": datetime.now().isoformat(timespec="seconds"),
            "market_day_ahead_cards": list(raw.get("market_day_ahead_cards") or []),
            "market_realtime_cards": list(raw.get("market_realtime_cards") or []),
            "errors": dict(raw.get("errors") or {}),
        }
    )
    fd, tmp_name = tempfile.mkstemp(
        prefix=".preview_cache-", suffix=".tmp", dir=str(target.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def load_preview_cache(config: AppConfig, analysis_date: date) -> dict[str, Any] | None:
    target = preview_cache_path(config)
    if not target.is_file():
        return None
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("report_date") != analysis_date.isoformat():
        return None
    return payload


def _card_value_by_label(cards: list[dict[str, Any]], label: str) -> float | None:
    for card in cards or []:
        if str(card.get("label") or "") == label and not card.get("pending"):
            val = _finite_number(card.get("value"))
            if val is not None:
                return val
    return None


def _extract_local_prices(
    analysis_date: date,
    *,
    day_report: str | Path | None = None,
    previous_report: str | Path | None = None,
    d2_report: str | Path | None = None,
    progress: Callable[[str], None] = lambda _msg: None,
) -> tuple[dict[str, dict[str, float]], list[str]]:
    prices: dict[str, dict[str, float]] = {"day_ahead": {}, "realtime": {}}
    warnings: list[str] = []

    day_path = Path(str(day_report)).expanduser() if day_report and str(day_report).strip() else None
    if day_path is not None and day_path.is_file():
        progress("正在解析 D 日收益表的全省日前均价…")
        try:
            day_data = parse_daily_report_workbook(day_path)
            day_val = _card_value_by_label(
                (day_data.get("market") or {}).get("day_ahead") or [],
                "全省日前均价",
            )
            if day_val is not None:
                prices["day_ahead"]["value"] = day_val
            else:
                warnings.append("D 日收益表未识别到全省日前均价，可手动填写。")
        except Exception as exc:
            warnings.append(f"读取 D 日收益表均价失败：{exc}")
    else:
        warnings.append("未找到 D 日收益表，日前全省市场均价当前值已留空。")

    prev_expected = analysis_date - timedelta(days=1)
    prev_path = (
        Path(str(previous_report)).expanduser()
        if previous_report and str(previous_report).strip()
        else None
    )
    if prev_path is not None and prev_path.is_file():
        progress("正在解析 D-1 日收益表的全省日前均价…")
        try:
            prev_data = parse_day_ahead_comparison_workbook(prev_path)
            detected = str(prev_data.get("report_date") or "")
            if detected == prev_expected.isoformat():
                prev_val = _card_value_by_label(
                    prev_data.get("market_cards") or [],
                    "全省日前均价",
                )
                if prev_val is not None:
                    prices["day_ahead"]["comparison"] = prev_val
                else:
                    warnings.append("D-1 日收益表未识别到全省日前均价，日前均价对比值已留空。")
            else:
                warnings.append(
                    f"D-1 日收益表日期为 {detected or '未知'}，应为 {prev_expected.isoformat()}，日前均价对比值已留空。"
                )
        except Exception as exc:
            warnings.append(f"读取 D-1 日收益表均价失败：{exc}")
    else:
        warnings.append("未选择 D-1 日收益表，日前全省市场均价对比值已留空（补选后可点击「重新抓取」）。")

    d2_expected = analysis_date - timedelta(days=2)
    d2_path = (
        Path(str(d2_report)).expanduser()
        if d2_report and str(d2_report).strip()
        else None
    )
    if d2_path is not None and d2_path.is_file():
        progress("正在解析 D-2 日收益表的全省实时均价…")
        try:
            d2_data = parse_daily_report_workbook(d2_path)
            detected = str(d2_data.get("report_date") or "")
            if detected == d2_expected.isoformat():
                d2_market = d2_data.get("market") or {}
                rt_val = _card_value_by_label(d2_market.get("realtime") or [], "全省实时均价")
                da_val = _card_value_by_label(d2_market.get("day_ahead") or [], "全省日前均价")
                if rt_val is not None:
                    prices["realtime"]["value"] = rt_val
                else:
                    warnings.append("D-2 日收益表未识别到全省实时均价，实时均价当前值已留空。")
                if da_val is not None:
                    prices["realtime"]["comparison"] = da_val
                else:
                    warnings.append("D-2 日收益表未识别到同日全省日前均价，实时均价对比值已留空。")
            else:
                warnings.append(
                    f"D-2 日收益表日期为 {detected or '未知'}，应为 {d2_expected.isoformat()}，实时均价已留空。"
                )
        except Exception as exc:
            warnings.append(f"读取 D-2 日收益表均价失败：{exc}")
    else:
        warnings.append("未选择 D-2 日收益表，实时全省市场均价已留空（补选后可点击「重新抓取」）。")

    return prices, warnings


def cards_to_preview_data(
    analysis_date: date,
    *,
    day_ahead_cards: list[dict[str, Any]] | None = None,
    realtime_cards: list[dict[str, Any]] | None = None,
    local_prices: dict[str, dict[str, float]] | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, dict[str, str]]]]:
    """Convert market cards + local prices into the 9-field preview table payload."""
    data: dict[str, Any] = {
        "report_date": analysis_date.isoformat(),
        "day_ahead": {},
        "realtime": {},
    }
    sources: dict[str, dict[str, dict[str, str]]] = {"day_ahead": {}, "realtime": {}}
    local_prices = local_prices or {}

    for period, cards, thermal_label, label_idx in (
        ("day_ahead", day_ahead_cards or [], "市场开机", 1),
        ("realtime", realtime_cards or [], "在线机组数", 2),
    ):
        by_label = {str(card.get("label") or ""): card for card in cards if isinstance(card, dict)}
        period_data: dict[str, dict[str, int | float]] = {}
        period_sources: dict[str, dict[str, str]] = {}

        for spec in _CARD_FIELD_SPECS:
            key = spec[0]
            label = spec[label_idx]
            card = by_label.get(label)
            if not card:
                continue
            pair: dict[str, int | float] = {}
            src: dict[str, str] = {}
            val = None if card.get("pending") else _clean_number(card.get("value"))
            comp = _clean_number(card.get("comparison_value"))
            if comp is None and val is not None:
                delta = _finite_number(card.get("delta"))
                if delta is not None:
                    comp = _clean_number(val - delta)
            if val is not None:
                pair["value"] = val
                src["value"] = str(card.get("value_source_kind") or card.get("source_kind") or "website")
            if comp is not None:
                pair["comparison"] = comp
                src["comparison"] = str(
                    card.get("comparison_source_kind") or card.get("source_kind") or "website"
                )
            if pair:
                period_data[key] = pair
                period_sources[key] = src

        thermal_card = by_label.get(thermal_label) or {}
        breakdown = thermal_card.get("thermal_breakdown") or {}
        if isinstance(breakdown, dict):
            for fuel in ("coal", "gas"):
                pair = {}
                src = {}
                val = _clean_number(breakdown.get(fuel), integer=True)
                comp = _clean_number(breakdown.get(f"{fuel}_comparison"), integer=True)
                if val is not None:
                    pair["value"] = val
                    src["value"] = "website"
                if comp is not None:
                    pair["comparison"] = comp
                    src["comparison"] = "website"
                if pair:
                    period_data[fuel] = pair
                    period_sources[fuel] = src

        price_pair: dict[str, int | float] = {}
        price_src: dict[str, str] = {}
        period_local = local_prices.get(period) or {}
        for side in ("value", "comparison"):
            cleaned = _clean_number(period_local.get(side))
            if cleaned is not None:
                price_pair[side] = cleaned
                price_src[side] = "workbook"
        if price_pair:
            period_data["price"] = price_pair
            period_sources["price"] = price_src

        data[period] = period_data
        sources[period] = period_sources

    return data, sources


def _credentials_configured(workspace: Path) -> bool:
    try:
        saved = CredentialStore(workspace).load()
    except Exception:
        return False
    return bool(str(saved.get("username") or "").strip() and str(saved.get("password") or ""))


@with_native_session
@reuse_workbook_inputs
def fetch_market_preview(
    config: AppConfig,
    analysis_date: date,
    *,
    day_report: str | Path | None = None,
    previous_report: str | Path | None = None,
    d2_report: str | Path | None = None,
    progress: Callable[[str], None] = lambda _msg: None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Fetch local workbook prices and website market cards with fault tolerance."""
    if cancel_event is not None and cancel_event.is_set():
        raise MarketFetchCancelled("已取消市场数据抓取。")

    local_prices, warnings = _extract_local_prices(
        analysis_date,
        day_report=day_report,
        previous_report=previous_report,
        d2_report=d2_report,
        progress=progress,
    )

    if cancel_event is not None and cancel_event.is_set():
        raise MarketFetchCancelled("已取消市场数据抓取。")

    day_ahead_cards: list[dict[str, Any]] = []
    realtime_cards: list[dict[str, Any]] = []
    website_fetched = False

    if not _credentials_configured(config.workspace):
        warnings.insert(0, "未配置清能网站账号，请前往设置配置或手动填写。")
        progress("未配置清能网站账号，已加载本地收益表均价。")
    else:
        realtime_date = analysis_date - timedelta(days=2)
        progress(f"正在抓取清能网站市场数据（日前 {analysis_date.isoformat()} / 实时 {realtime_date.isoformat()}）…")
        try:
            raw = collect_realtime_market_comparison(
                config,
                realtime_date,
                progress,
                day_ahead_date=analysis_date,
                allow_partial_market=True,
                cancel_event=cancel_event,
            )
            day_ahead_cards = list(raw.get("market_day_ahead_cards") or [])
            realtime_cards = list(raw.get("market_realtime_cards") or [])
            website_fetched = True
            for topic, err in (raw.get("errors") or {}).items():
                label = _ERROR_TOPIC_LABELS.get(topic, topic)
                warnings.append(f"清能网站部分指标未取到（{label}）：{err}")
            try:
                save_preview_cache(config, analysis_date, raw)
            except Exception as exc:
                warnings.append(f"写入预览缓存失败（不影响本次展示）：{exc}")
        except MarketFetchCancelled:
            raise
        except Exception as exc:
            warnings.insert(0, f"清能网站抓取失败：{exc}；已保留本地均价，可手动填写或点击「重新抓取」。")

    data, sources = cards_to_preview_data(
        analysis_date,
        day_ahead_cards=day_ahead_cards,
        realtime_cards=realtime_cards,
        local_prices=local_prices,
    )
    return {
        "report_date": analysis_date.isoformat(),
        "data": data,
        "sources": sources,
        "warnings": warnings,
        "website_fetched": website_fetched,
    }
