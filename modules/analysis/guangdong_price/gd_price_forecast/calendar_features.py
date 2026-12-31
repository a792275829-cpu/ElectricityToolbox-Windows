"""Build forecast features from the shared Chinese public-holiday calendar."""

import pandas as pd

from shared.common.calendar import CALENDAR_SOURCES, load_calendars


def calendar_config():
    """Send the same validated built-in or user-replaced years to Rust."""
    calendars = load_calendars()
    return {
        "years": sorted(calendars),
        "adjusted": sorted(d.isoformat() for cal in calendars.values() for d in cal.adjusted_workdays),
        "periods": [(kind, start.isoformat(), end.isoformat())
                    for _, cal in sorted(calendars.items()) for kind, start, end in cal.periods],
    }


def calendar_features(dates: pd.Series) -> pd.DataFrame:
    calendars = load_calendars()
    periods = [
        (kind, pd.Timestamp(start), pd.Timestamp(end))
        for _, calendar in sorted(calendars.items())
        for kind, start, end in calendar.periods
    ]
    holidays = {day for calendar in calendars.values() for day in calendar.holidays}
    adjusted = {day for calendar in calendars.values() for day in calendar.adjusted_workdays}

    def workday(d):
        day = d.date()
        return day in adjusted or (day.weekday() < 5 and day not in holidays)
    rows = {}
    for day in pd.to_datetime(dates).dt.normalize().unique():
        day = pd.Timestamp(day)
        known = day.year in calendars
        row = dict(calendar_known=int(known), is_workday=int(workday(day)) if known else float('nan'),
                   is_adjusted_workday=int(day.date() in adjusted), holiday_kind=0, holiday_length=0,
                   holiday_day=0, holiday_days_remaining=0, is_holiday_last=0,
                   post_holiday_workday=0, days_until_holiday=29, days_after_holiday=29)
        for kind, start, end in periods:
            if start <= day <= end:
                row.update(holiday_kind=kind, holiday_length=(end-start).days+1,
                           holiday_day=(day-start).days+1, holiday_days_remaining=(end-day).days,
                           is_holiday_last=int(day == end))
            if start > day:
                row['days_until_holiday'] = min(row['days_until_holiday'], (start-day).days)
            if end < day:
                elapsed = (day-end).days
                row['days_after_holiday'] = min(row['days_after_holiday'], elapsed)
                if elapsed <= 10 and workday(day):
                    count = sum(workday(d) for d in pd.date_range(end+pd.Timedelta(days=1), day))
                    if count <= 5:
                        row['post_holiday_workday'] = count
        rows[day] = row
    lookup = pd.DataFrame.from_dict(rows, orient='index')
    return lookup.reindex(pd.to_datetime(dates).dt.normalize()).set_axis(dates.index)
