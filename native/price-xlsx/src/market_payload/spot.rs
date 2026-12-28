//! Validate the selected station's daily clearing prices without workbook I/O.
use super::{num, R};
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::HashSet;

pub(super) fn price_days(p: &Value) -> R {
    let expected = Vec::<&str>::deserialize(&p["expected"])?;
    let wanted: HashSet<_> = expected.iter().copied().collect();
    let rows = p["rows"].as_array().ok_or("missing spot price rows")?;
    let mut accepted = HashSet::new();
    let mut prices = Vec::new();
    let mut issues = Vec::new();
    'rows: for (i, row) in rows.iter().enumerate() {
        let day = row[0].as_str().ok_or("missing spot price date")?;
        if !wanted.contains(day) {
            continue;
        }
        let points = row[1].as_array().ok_or("missing spot price array")?;
        if points.len() != 24 {
            issues.push(json!([i, "count", points.len()]));
            continue;
        }
        let mut values = [0.0; 24];
        for (hour, point) in points.iter().enumerate() {
            let Some(value) = num(point) else {
                issues.push(json!([i, "value", hour]));
                continue 'rows;
            };
            values[hour] = value;
        }
        if !accepted.insert(day) {
            issues.push(json!([i, "duplicate", null]));
            break;
        }
        prices.push((day, values));
    }
    // Preserve caller order, including repeated requested dates.
    let missing: Vec<_> = expected
        .into_iter()
        .filter(|day| !accepted.contains(day))
        .collect();
    Ok(json!({"prices":prices, "issues":issues, "missing":missing}))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn only_complete_rows_reserve_a_date() {
        let points = vec!["-1.25"; 24];
        let mut invalid = json!(points);
        invalid[6] = json!(false);
        let p = json!({"expected":["b","a","c"],"rows":[
            ["a",[]],["x",[]],["a",invalid],["a",points],["a",points]
        ]});
        let out = price_days(&p).unwrap();
        assert_eq!(
            out["issues"],
            json!([[0, "count", 0], [2, "value", 6], [4, "duplicate", null]])
        );
        assert_eq!(out["prices"], json!([["a", vec![-1.25; 24]]]));
        assert_eq!(out["missing"], json!(["b", "c"]));
    }
}
