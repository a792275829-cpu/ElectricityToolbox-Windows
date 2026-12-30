//! Expand the caller's validated holiday definitions once per distinct date.
use super::{add, Datelike, Duration, HashSet, NaiveDate, Value, E};

const NAMES: [&str; 11] = [
    "calendar_known",
    "is_workday",
    "is_adjusted_workday",
    "holiday_kind",
    "holiday_length",
    "holiday_day",
    "holiday_days_remaining",
    "is_holiday_last",
    "post_holiday_workday",
    "days_until_holiday",
    "days_after_holiday",
];

pub(super) fn append(
    out: &mut Vec<(String, Vec<f64>)>,
    groups: &std::collections::BTreeMap<NaiveDate, Vec<usize>>,
    rows: usize,
    config: &Value,
) -> Result<(), E> {
    let date = |v: &Value| -> Result<NaiveDate, E> {
        Ok(NaiveDate::parse_from_str(
            v.as_str().ok_or("invalid calendar date")?,
            "%Y-%m-%d",
        )?)
    };
    let years: HashSet<i32> = serde_json::from_value(config["years"].clone())?;
    let adjusted = config["adjusted"]
        .as_array()
        .ok_or("missing adjusted workdays")?
        .iter()
        .map(date)
        .collect::<Result<HashSet<_>, _>>()?;
    let mut periods = Vec::new();
    for period in config["periods"]
        .as_array()
        .ok_or("missing holiday periods")?
    {
        let kind = period[0].as_i64().ok_or("invalid holiday kind")?;
        let (start, end) = (date(&period[1])?, date(&period[2])?);
        if start > end || !(1..=7).contains(&kind) {
            return Err("invalid holiday period".into());
        }
        periods.push((kind, start, end));
    }
    let workday = |d: NaiveDate| {
        adjusted.contains(&d)
            || (d.weekday().num_days_from_monday() < 5
                && !periods
                    .iter()
                    .any(|&(_, start, end)| start <= d && d <= end))
    };
    let mut columns = vec![vec![0.; rows]; NAMES.len()];
    for (&day, indices) in groups {
        let known = years.contains(&day.year());
        let mut values = [0.; NAMES.len()];
        values[0] = u8::from(known) as f64;
        values[1] = if known {
            u8::from(workday(day)) as f64
        } else {
            f64::NAN
        };
        values[2] = u8::from(adjusted.contains(&day)) as f64;
        values[9] = 29.;
        values[10] = 29.;
        let mut nearest_post_elapsed = i64::MAX;
        for &(kind, start, end) in &periods {
            if day < start {
                values[9] = values[9].min((start - day).num_days() as f64);
            } else if day > end {
                let elapsed = (day - end).num_days();
                values[10] = values[10].min(elapsed as f64);
                if elapsed <= 10 && elapsed < nearest_post_elapsed && workday(day) {
                    let count = (1..=elapsed)
                        .filter(|&i| workday(end + Duration::days(i)))
                        .count();
                    if count <= 5 {
                        values[8] = count as f64;
                        nearest_post_elapsed = elapsed;
                    }
                }
            } else {
                values[3] = kind as f64;
                values[4] = (end - start).num_days() as f64 + 1.;
                values[5] = (day - start).num_days() as f64 + 1.;
                values[6] = (end - day).num_days() as f64;
                values[7] = u8::from(day == end) as f64;
            }
        }
        for (column, value) in columns.iter_mut().zip(values) {
            for &index in indices {
                column[index] = value;
            }
        }
    }
    for (name, column) in NAMES.into_iter().zip(columns) {
        add(out, name, column);
    }
    Ok(())
}
