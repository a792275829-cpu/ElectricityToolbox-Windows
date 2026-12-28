//! Resolve the one same-day table and validate its 24 rows plus total.
//! Python supplies styled cells and resolved merged anchors, and renders the result.
use super::{arr, txt, R};
use serde_json::{json, Value};

fn compact(v: &Value) -> String {
    txt(v).split_whitespace().collect()
}
fn hour(s: &Value) -> Option<usize> {
    let text = s.as_str()?.trim().replace('：', ":");
    let (h, minute) = text.split_once(':')?;
    if !matches!(minute, "00" | "00:00") || h.len() > 2 || !h.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    h.parse::<usize>().ok().filter(|h| *h < 24)
}
fn pending(message: &str) -> R {
    Ok(json!({"pending":message}))
}

pub(super) fn locate(p: &Value) -> R {
    let titles = arr(&p["titles"]);
    if titles.len() > 1 {
        return pending("工作簿中存在多个同日全天出清明细，无法唯一定位。");
    }
    let Some(title) = titles.first().and_then(Value::as_u64) else {
        return pending("所选实时日期工作簿未找到同日全天出清明细。");
    };
    if !(1..=1000).contains(&title) {
        return Err("无效的出清明细标题行".into());
    }
    let title = title as usize;
    let labels = arr(&p["labels"]);
    let invalid = "全天出清明细缺少完整表头或0:00记录。";
    let Some(start) = (2..=12).find(|&n| labels.get(n).and_then(hour) == Some(0)) else {
        return pending(invalid);
    };
    let Some(header) = (1..start).find(|&n| {
        labels
            .get(n)
            .is_some_and(|v| matches!(compact(v).as_str(), "时刻" | "时间"))
    }) else {
        return pending(invalid);
    };
    let end = start + 24;
    if !(0..24).all(|h| labels.get(start + h).and_then(hour) == Some(h))
        || !labels
            .get(end)
            .is_some_and(|v| matches!(compact(v).as_str(), "合计" | "总计" | "全天合计"))
        || arr(&p["hidden"])
            .iter()
            .filter_map(Value::as_u64)
            .any(|r| ((header + title) as u64..=(end + title) as u64).contains(&r))
    {
        return pending("全天出清明细的24小时、合计行或可见表头不完整。");
    }
    Ok(json!({"title":title,"header":title+header,"first":title+start}))
}

pub(super) fn grid(p: &Value) -> R {
    let columns = arr(&p["columns"]);
    if columns.is_empty() || columns.len() > 80 || !columns.len().is_multiple_of(4) {
        return pending("全天出清明细的日前/实时量价列不完整。");
    }
    let mut groups = Vec::new();
    for (i, col) in columns.iter().enumerate() {
        let period = if i % 4 < 2 {
            "日前出清"
        } else {
            "实时出清"
        };
        let metric = if i % 2 == 0 { "电量" } else { "电价" };
        if compact(&col[2]) != metric || compact(&col[1]) != period {
            return pending("全天出清明细表头与日前/实时电量电价结构不符。");
        }
        if i % 4 == 0 {
            let name = compact(&col[0]);
            if name.is_empty() || columns[i..i + 4].iter().any(|c| compact(&c[0]) != name) {
                return pending("全天出清明细缺少完整的单位列组。");
            }
            groups.push(name);
        }
    }
    let rows = arr(&p["rows"]);
    if rows.len() != 25 || rows.iter().any(|r| arr(r).len() != columns.len()) {
        return Err("全天出清明细矩阵大小不符".into());
    }
    let values: Vec<Vec<Option<f64>>> = rows
        .iter()
        .map(|row| {
            arr(row)
                .iter()
                .map(|v| {
                    v.as_f64()
                        .or_else(|| v.as_str()?.trim().parse().ok())
                        .filter(|f| f.is_finite())
                })
                .collect()
        })
        .collect();
    Ok(json!({"groups":groups,"values":values}))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn full_day_requires_whole_hour() {
        assert_eq!(hour(&json!(" 08：00:00 ")), Some(8));
        for s in ["24:00", "000:00", "1:30", "8:00:01"] {
            assert_eq!(hour(&json!(s)), None)
        }
    }
}
