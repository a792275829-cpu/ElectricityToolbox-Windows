"""Chinese public holidays and adjusted workdays shared by reports and forecasts."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path


@dataclass(frozen=True)
class YearCalendar:
    periods: tuple[tuple[int, date, date], ...]
    holidays: frozenset[date]
    adjusted_workdays: frozenset[date]


def _parse_year(year: int, periods, adjusted_workdays) -> YearCalendar:
    parsed = []
    holidays = set()
    for kind, first, last in periods:
        start, end = date.fromisoformat(first), date.fromisoformat(last)
        if (type(kind) is not int or not 1 <= kind <= 7 or start > end
                or start.year not in {year - 1, year} or end.year != year
                or (start.year != year and (start.month != 12 or end.month != 1))):
            raise ValueError("节假日类别或日期范围无效")
        days = {start + timedelta(days=offset) for offset in range((end - start).days + 1)}
        if holidays & days:
            raise ValueError("节假日日期重叠")
        holidays.update(days)
        parsed.append((kind, start, end))
    adjusted = frozenset(date.fromisoformat(value) for value in adjusted_workdays)
    if any(day.year != year for day in adjusted) or holidays.intersection(adjusted):
        raise ValueError("调休工作日年份无效或与节假日重叠")
    return YearCalendar(tuple(sorted(parsed, key=lambda period: period[1])), frozenset(holidays), adjusted)


CALENDAR_SOURCES = {
    2024: "https://www.beijing.gov.cn/fuwu/bmfw/sy/jrts/202310/t20231025_3286455.html",
    2025: "https://www.bjsjs.gov.cn/ywdt/sjsdt/202502/t20250206_476202_sjs.shtml",
    2026: "https://www.beijing.gov.cn/zhengce/zhengcefagui/202511/t20251104_4258873.html",
    2027: "https://www.dxh.gov.cn/ZWGK/zc_zwgk/ZFWJ/TZGG/202611/t20261106_2875104.shtml",
}

BUILTIN_CALENDARS = {
    2024: _parse_year(2024, (
        (1, "2023-12-30", "2024-01-01"), (2, "2024-02-10", "2024-02-17"),
        (3, "2024-04-04", "2024-04-06"), (4, "2024-05-01", "2024-05-05"),
        (5, "2024-06-08", "2024-06-10"), (6, "2024-09-15", "2024-09-17"),
        (7, "2024-10-01", "2024-10-07"),
    ), ("2024-02-04", "2024-02-18", "2024-04-07", "2024-04-28", "2024-05-11",
        "2024-09-14", "2024-09-29", "2024-10-12")),
    # 2025 年中秋节和国庆节合并放假，沿用预测模型的国庆假期分类。
    2025: _parse_year(2025, (
        (1, "2025-01-01", "2025-01-01"), (2, "2025-01-28", "2025-02-04"),
        (3, "2025-04-04", "2025-04-06"), (4, "2025-05-01", "2025-05-05"),
        (5, "2025-05-31", "2025-06-02"), (7, "2025-10-01", "2025-10-08"),
    ), ("2025-01-26", "2025-02-08", "2025-04-27", "2025-09-28", "2025-10-11")),
    2026: _parse_year(2026, (
        (1, "2026-01-01", "2026-01-03"), (2, "2026-02-15", "2026-02-23"),
        (3, "2026-04-04", "2026-04-06"), (4, "2026-05-01", "2026-05-05"),
        (5, "2026-06-19", "2026-06-21"), (6, "2026-09-25", "2026-09-27"),
        (7, "2026-10-01", "2026-10-07"),
    ), ("2026-01-04", "2026-02-14", "2026-02-28", "2026-05-09", "2026-09-20", "2026-10-10")),
    2027: _parse_year(2027, (
        (1, "2027-01-01", "2027-01-03"), (2, "2027-02-05", "2027-02-13"),
        (3, "2027-04-03", "2027-04-05"), (4, "2027-05-01", "2027-05-05"),
        (5, "2027-06-09", "2027-06-09"), (6, "2027-09-15", "2027-09-15"),
        (7, "2027-10-01", "2027-10-07"),
    ), ("2027-01-31", "2027-02-14", "2027-05-08", "2027-09-26", "2027-10-09")),
}


def load_calendars(path: Path | None = None) -> dict[int, YearCalendar]:
    """Load year replacements from ~/.toolbox/calendar/holidays.json.

    Each year object contains "holidays" as [kind, first, last] lists and
    "adjusted_workdays" as ISO dates. The two lists replace a full year.
    """
    if path is None:
        path = Path.home() / ".toolbox" / "calendar" / "holidays.json"
    calendars = BUILTIN_CALENDARS.copy()
    logger = logging.getLogger(__name__)
    try:
        overrides = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(overrides, dict):
            raise ValueError("应按年份提供日历对象")
    except FileNotFoundError:
        return calendars
    except (OSError, ValueError) as exc:
        logger.warning("无法读取节假日日历，使用内置数据：%s", exc)
        return calendars

    for key, entry in overrides.items():
        try:
            if len(key) != 4 or not key.isascii() or not key.isdecimal():
                raise ValueError("年份必须是四位数字")
            year = int(key)
            if year < 2024 or not isinstance(entry, dict):
                raise ValueError("年份或日历对象无效")
            periods, adjusted = entry["holidays"], entry["adjusted_workdays"]
            if not isinstance(periods, list) or not isinstance(adjusted, list):
                raise ValueError("节假日和调休工作日必须是列表")
            calendars[year] = _parse_year(year, periods, adjusted)
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning("忽略格式无效的 %r 年节假日日历，保留内置数据：%s", key, exc)
    return calendars
