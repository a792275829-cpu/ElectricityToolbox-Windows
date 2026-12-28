//! Pure reductions for the daily report. Python owns API access and Office output.
use super::{arr, num, rounded, R};
use chrono::NaiveDate;
use serde_json::{json, Value};
use std::collections::{BTreeMap, HashMap};

fn version(period: &Value) -> &str {
    period["versionDate"].as_str().unwrap_or_default()
}

// A later row wins only for a newer version. Iterate days in calendar order
// so equal extrema keep the first timestamp, even for unsorted responses.
fn latest<'a>(periods: &'a Value, start: &str, end: &str) -> BTreeMap<&'a str, &'a Value> {
    let mut days = BTreeMap::new();
    for row in arr(periods) {
        let Some(day) = row["date"].as_str() else {
            continue;
        };
        if day < start || day > end || NaiveDate::parse_from_str(day, "%Y-%m-%d").is_err() {
            continue;
        }
        let best = days.entry(day).or_insert(row);
        if version(row) > version(best) {
            *best = row;
        }
    }
    days
}

pub(super) fn load_summary(p: &Value) -> R {
    let start = p["start"].as_str().ok_or("缺少负荷开始日期")?;
    let end = p["end"].as_str().ok_or("缺少负荷结束日期")?;
    let point = p["point"]
        .as_u64()
        .filter(|&n| n == 24 || n == 96)
        .ok_or("负荷点数应为 24 或 96")? as usize;
    let periods = latest(&p["periods"], start, end);
    if periods.is_empty() {
        return Ok(json!({"error": "empty"}));
    }
    let expected_days = (end.parse::<NaiveDate>()? - start.parse::<NaiveDate>()?).num_days() + 1;
    let mut energy = (periods.len() as i64 == expected_days).then_some(0.0);
    let mut total = 0.0;
    let mut count = 0;
    let mut newest = "";
    let mut high = (f64::NEG_INFINITY, "", 0);
    let mut low = (f64::INFINITY, "", 0);
    for (&day, &period) in &periods {
        newest = newest.max(version(period));
        energy = energy.zip(num(&period["sum"])).map(|(sum, n)| sum + n);
        let values = arr(&period["loadVal"]);
        if values.len() > point {
            return Ok(json!({"error": "excess", "day": day}));
        }
        for (index, raw) in values.iter().enumerate() {
            let Some(value) = num(raw) else { continue };
            total += value;
            count += 1;
            if value > high.0 {
                high = (value, day, index);
            }
            if value < low.0 {
                low = (value, day, index);
            }
        }
    }
    if count == 0 {
        return Ok(json!({"error": "invalid"}));
    }
    let timestamp = |day: &str, index: usize| {
        let minutes = index * (1440 / point);
        format!(
            "{} {:02}:{:02}",
            day.replace('-', "/"),
            minutes / 60,
            minutes % 60
        )
    };
    Ok(json!({
        "missingPointCount": expected_days * point as i64 - count,
        "startDate": start, "endDate": end, "versionDate": newest,
        "dayCount": periods.len(), "pointCount": count,
        "maxValue": high.0, "maxTime": timestamp(high.1, high.2),
        "minValue": low.0, "minTime": timestamp(low.1, low.2),
        "avgValue": total / count as f64, "totalEnergy": energy
    }))
}

pub(super) fn load_info(p: &Value) -> R {
    let date = p["date"].as_str().ok_or("缺少负荷日期")?;
    let summarize = |periods: &Value| {
        let days = latest(periods, date, date);
        let Some(row) = days.get(date) else {
            return json!({"max": null, "min": null, "avg": null, "sum": null});
        };
        json!({
            "max": num(&row["max"]), "min": num(&row["min"]),
            "avg": num(&row["avg"]), "sum": num(&row["sum"]),
            "maxDate": row["maxDate"], "minDate": row["minDate"]
        })
    };
    let series = p["series"].as_array().ok_or("负荷序列应为数组")?;
    // An array preserves the input load type order across JSON implementations.
    Ok(Value::Array(
        series
            .iter()
            .map(|row| {
                json!({
                    "loadType": row["loadType"],
                    "dayAhead": summarize(&row["forecastPeriodList"]),
                    "actual": summarize(&row["actualPeriodList"])
                })
            })
            .collect(),
    ))
}

pub(super) fn forecast(p: &Value) -> R {
    let values = p["values"].as_array().ok_or("海风预测应为数组")?;
    let points: Vec<_> = values.iter().map(num).collect();
    let count = points.iter().flatten().count();
    let mut hours = [None; 24];
    for (hour, chunk) in hours.iter_mut().zip(points.chunks_exact(4)) {
        *hour = chunk
            .iter()
            .copied()
            .sum::<Option<f64>>()
            .map(|sum| rounded(sum / 4.0, 4));
    }
    let sum = (count == 96 && points.len() == 96).then(|| points.iter().flatten().sum::<f64>());
    Ok(json!({
        "pointCount": count, "hours": hours, "rawValues": points,
        "dailyTotal": sum.map(|n| rounded(n / 4.0, 4)),
        "dailyAverage": sum.map(|n| rounded(n / 96.0, 4))
    }))
}

pub(super) fn prices(p: &Value) -> R {
    let valid = |key: &str| arr(&p[key]).iter().filter_map(num).collect::<Vec<_>>();
    let avg = valid("avgList");
    let high = valid("maxList");
    let low = valid("minList");
    let mean = (!avg.is_empty()).then(|| rounded(avg.iter().sum::<f64>() / avg.len() as f64, 4));
    Ok(json!({
        "pointCount": avg.len(), "dailyAvgPrice": mean,
        "maxPrice": high.iter().copied().reduce(f64::max).map(|n| rounded(n, 4)),
        "minPrice": low.iter().copied().reduce(f64::min).map(|n| rounded(n, 4)),
        "avgList": avg, "maxList": high, "minList": low, "hasData": !avg.is_empty()
    }))
}

#[derive(Default)]
struct Company<'a> {
    units: Vec<&'a str>,
    actual: HashMap<(&'a str, &'a str), &'a Value>,
    plans: HashMap<(&'a str, &'a str), &'a Value>,
    plan_date: Option<&'a str>,
}

pub(super) fn energy_blocks(p: &Value) -> R {
    let mut companies = HashMap::<&str, Company>::new();
    let mut first_name = HashMap::new();
    for row in p["rows"].as_array().ok_or("上网电量明细应为数组")? {
        let company = row["company"].as_str().ok_or("缺少公司")?;
        let unit = row["unit"].as_str().ok_or("缺少机组")?;
        let time = row["time"].as_str().ok_or("缺少时段")?;
        let display = p["names"][company].as_str().unwrap_or(company);
        first_name.entry(display).or_insert(company);
        let group = companies.entry(company).or_default();
        if !group.units.contains(&unit) {
            group.units.push(unit);
        }
        group
            .actual
            .insert((time, unit), row.get("onlineEle").ok_or("缺少上网电量")?);
        if let Some(value) = row.get("planEle") {
            let date = row.get("planDate").ok_or("缺少计划日期")?.as_str();
            if group.plan_date.is_some() && group.plan_date != date {
                return Ok(json!({"error": "plan_date"}));
            }
            group.plan_date = date;
            group.plans.insert((time, unit), value);
        }
    }
    let mut blocks = Vec::new();
    for name in p["order"].as_array().ok_or("缺少公司顺序")? {
        let display = name.as_str().ok_or("公司名称无效")?;
        let Some(&raw) = first_name.get(display) else {
            continue;
        };
        let group = &companies[raw];
        let mut rows = Vec::with_capacity(24);
        for hour in 0..24 {
            let time = format!("{hour:02}:00");
            // An absent row defaults to zero. A reported blank must remain blank.
            let mut cells: Vec<_> = group
                .units
                .iter()
                .map(|&unit| {
                    group
                        .actual
                        .get(&(time.as_str(), unit))
                        .copied()
                        .cloned()
                        .unwrap_or(json!(0.0))
                })
                .collect();
            if group.plan_date.is_some_and(|date| !date.is_empty()) {
                cells.extend(group.units.iter().map(|&unit| {
                    group
                        .plans
                        .get(&(time.as_str(), unit))
                        .copied()
                        .cloned()
                        .unwrap_or(Value::Null)
                }));
            }
            rows.push(cells);
        }
        blocks.push(json!({"company": display, "units": group.units,
            "actual_count": group.units.len(), "plan_date": group.plan_date, "rows": rows}));
    }
    Ok(json!({"blocks": blocks}))
}
