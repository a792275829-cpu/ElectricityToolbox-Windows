"""Offline Chinese date types for report titles."""

from __future__ import annotations

from datetime import date

from shared.common.calendar import BUILTIN_CALENDARS, load_calendars

WEEKDAYS = "一二三四五六日"


HOLIDAYS_2026 = set(BUILTIN_CALENDARS[2026].holidays)
ADJUSTED_WORKDAYS_2026 = set(BUILTIN_CALENDARS[2026].adjusted_workdays)


def _date_type(value: date) -> str | None:
    """Return a confirmed date type, or None when the year's calendar is missing."""
    calendars = load_calendars()
    current = calendars.get(value.year)
    following = calendars.get(value.year + 1)
    if following is not None and value in following.holidays:
        return "节假日"
    if current is None:
        return None
    if value in current.adjusted_workdays:
        return "调休工作日（补班）"
    if value in current.holidays:
        return "节假日"
    if value.weekday() >= 5:
        return "周末休息日"
    return "工作日"


def is_workday(value: date) -> bool:
    """Keep the legacy boolean API and its weekday fallback for unconfigured years.

    The fallback is not an official holiday determination. Report titles use
    format_date_status instead so missing calendars are explicitly marked.
    """
    status = _date_type(value)
    if status is None:
        return value.weekday() < 5
    return status in {"工作日", "调休工作日（补班）"}


def format_date_status(value: date) -> str:
    status = _date_type(value) or "日历待更新"
    return (
        f"{value.month}月{value.day}日，"
        f"周{WEEKDAYS[value.weekday()]}，{status}"
    )
