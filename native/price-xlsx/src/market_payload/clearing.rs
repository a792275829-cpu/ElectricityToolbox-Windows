//! Locate clearing metrics in a bounded header grid, preserving worksheet order.
use super::R;
use serde::Deserialize;
use serde_json::{json, Value};

type Query<'a> = (&'a str, Vec<&'a str>, bool);

struct Headers<'a> {
    raw: Vec<Vec<Option<&'a str>>>,
    merged: Vec<Vec<Option<&'a str>>>,
}

impl<'a> Headers<'a> {
    fn read(p: &'a Value) -> Result<Self, Box<dyn std::error::Error>> {
        // null denotes a merged placeholder. Empty strings are unmerged blank cells.
        let grid = Vec::<Vec<Option<&str>>>::deserialize(&p["grid"])?;
        let ranges = Vec::<[usize; 4]>::deserialize(&p["ranges"])?;
        let width = grid.first().map_or(0, Vec::len);
        if width > 80 || grid.len() > 80 || grid.iter().any(|r| r.len() != width) {
            return Err("invalid clearing header grid".into());
        }
        let mut headers = grid.clone();
        // First range wins even when its anchor is empty. Clip huge merges to the scan.
        for [top, left, bottom, right] in ranges {
            if top >= grid.len() || left >= width {
                continue;
            }
            let value = grid[top][left].unwrap_or_default();
            for (r, row) in headers
                .iter_mut()
                .enumerate()
                .take(bottom.saturating_add(1))
                .skip(top)
            {
                for (c, cell) in row
                    .iter_mut()
                    .enumerate()
                    .take(right.saturating_add(1))
                    .skip(left)
                {
                    if (r, c) != (top, left) && cell.is_none() {
                        *cell = Some(value);
                    }
                }
            }
        }

        Ok(Self {
            raw: grid,
            merged: headers,
        })
    }

    fn locate(&self, queries: &[Query], first_child: usize) -> Vec<Option<usize>> {
        let mut found = vec![None; queries.len()];
        for (row, values) in self.raw.iter().enumerate().skip(first_child.max(1)) {
            for (col, cell) in values.iter().enumerate() {
                let Some(child) = cell else {
                    continue;
                };
                if child.is_empty() {
                    continue;
                }
                for (i, (parent, children, exact)) in queries.iter().enumerate() {
                    if found[i].is_some() || !children.contains(child) {
                        continue;
                    }
                    if self.merged[row.saturating_sub(3)..row]
                        .iter()
                        .rev()
                        .any(|r| {
                            let header = r[col].unwrap_or_default();
                            if *exact {
                                header == *parent
                            } else {
                                header.contains(parent)
                            }
                        })
                    {
                        found[i] = Some(col + 1);
                    }
                }
            }
        }

        found
    }

    fn standalone(&self, label: &str, lookback: usize, standalone_only: bool) -> Option<usize> {
        for (r, row) in self
            .merged
            .iter()
            .enumerate()
            .skip(self.merged.len().saturating_sub(lookback))
        {
            for (c, cell) in row.iter().enumerate() {
                if *cell != Some(label) {
                    continue;
                }
                if standalone_only && r > 0 {
                    // The adapter maps dates and genuinely empty cells to the empty label.
                    let above = self.merged[r - 1][c].unwrap_or_default();
                    if !above.is_empty() && !above.starts_with("单位") {
                        continue;
                    }
                }
                return Some(c + 1);
            }
        }
        None
    }
}

pub(super) fn columns(p: &Value) -> R {
    let headers = Headers::read(p)?;
    let queries = Vec::<Query>::deserialize(&p["queries"])?;
    Ok(json!(headers.locate(&queries, 1)))
}

pub(super) fn day_metrics(p: &Value) -> R {
    let headers = Headers::read(p)?;
    let queries = std::collections::BTreeMap::<&str, Query>::deserialize(&p["queries"])?;
    let ordered: Vec<_> = queries.values().cloned().collect();
    let columns = headers.locate(&ordered, 1);
    let mut metrics = json!({});
    for ((key, (_, _, exact)), column) in queries.iter().zip(columns) {
        let col = if *key == "capacity_fee" && column.is_none() {
            headers.standalone("容量电费", headers.raw.len(), true)
        } else {
            column
        };
        let value = col.map(|c| &p["values"][c - 1]).unwrap_or(&Value::Null);
        metrics[*key] = match *key {
            "energy" | "price" if value.as_f64().is_some_and(|v| v.abs() < 1e-9) => Value::Null,
            _ if *exact => json!(super::num(value)),
            _ => value.clone(),
        };
    }
    let energy = metrics
        .as_object_mut()
        .unwrap()
        .remove("price_energy")
        .and_then(|v| v.as_f64())
        .filter(|&v| v != 0.0);
    let fee = metrics["electricity_fee"].as_f64();
    let combined = fee
        .zip(metrics["capacity_fee"].as_f64())
        .map(|(a, b)| a + b);
    let price = |amount: Option<f64>| {
        amount
            .zip(energy)
            .map(|(f, e)| f / e * 1000.0)
            .filter(|v| v.is_finite())
    };
    for (key, alias, amount) in [
        ("long_term_energy_price", "day_total_energy_price", fee),
        (
            "capacity_energy_price",
            "day_total_capacity_price",
            combined,
        ),
    ] {
        let value = price(amount);
        metrics[key] = json!(value);
        metrics[alias] = json!(value);
    }
    Ok(metrics)
}

// The workbook adapter encodes Python's nonfinite float values as strings.
pub(super) fn recap_number(value: &Value) -> Option<f64> {
    value.as_f64().or_else(|| value.as_str()?.parse().ok())
}

pub(super) fn recap_result(value: Option<f64>) -> Value {
    match value {
        Some(v) if !v.is_finite() => json!(v.to_string()),
        _ => json!(value),
    }
}

pub(super) fn realtime_energy(p: &Value) -> R {
    let headers = Headers::read(p)?;
    let start = p["first_child"]
        .as_u64()
        .filter(|v| *v <= 3)
        .ok_or("invalid realtime header offset")? as usize;
    let rows = <[Vec<Value>; 2]>::deserialize(&p["values"])?;
    let energy_column = headers.locate(&[("实时", vec!["电量"], false)], start)[0];
    let price_column = ["电能电价", "电能均价", "电能量均价（不含容量/机制）"]
        .iter()
        .find_map(|label| headers.standalone(label, 3, false));
    let value = |row: &[Value], col: Option<usize>| recap_number(row.get(col? - 1)?);
    let mut total = 0.0;
    let mut amount = 0.0;
    for row in &rows {
        let Some(energy) = value(row, energy_column) else {
            return Ok(json!([null, null]));
        };
        if energy.abs() < 1e-9 {
            continue;
        }
        let Some(price) = value(row, price_column) else {
            return Ok(json!([null, null]));
        };
        total += energy;
        amount += energy * price;
    }
    Ok(if total.abs() >= 1e-9 {
        json!([
            recap_result(Some(amount / total)),
            recap_result(Some(amount / 1000.0))
        ])
    } else {
        json!([null, null])
    })
}

pub(super) fn realtime_metrics(p: &Value) -> R {
    let headers = Headers::read(p)?;
    let start = p["first_child"]
        .as_u64()
        .filter(|v| *v <= 3)
        .ok_or("invalid realtime header offset")? as usize;
    let queries = std::collections::BTreeMap::<&str, Query>::deserialize(&p["queries"])?;
    let ordered: Vec<_> = queries.values().cloned().collect();
    let mut metrics = json!({});
    let value = |column: Option<usize>| column.map(|c| &p["values"][c - 1]).unwrap_or(&Value::Null);
    for (key, column) in queries.keys().zip(headers.locate(&ordered, start)) {
        let v = value(column);
        metrics[*key] = if matches!(*key, "energy" | "price" | "day_price")
            && v.as_f64().is_some_and(|n| n.abs() < 1e-9)
        {
            Value::Null
        } else {
            v.clone()
        };
    }
    // Alias priority precedes column order. A blank first match skips to the
    // next alias, never a second column with the same text.
    let aliases = std::collections::BTreeMap::<&str, Vec<&str>>::deserialize(&p["aliases"])?;
    for (key, names) in aliases {
        metrics[key] = names
            .iter()
            .map(|name| value(headers.standalone(name, 3, false)))
            .find(|v| !v.is_null())
            .cloned()
            .unwrap_or(Value::Null);
    }
    Ok(metrics)
}

// Only an unambiguous deviation column may supply amounts for the narrative.
fn deviation_column(headers: &Headers) -> Option<usize> {
    let mut found = None;
    for (r, row) in headers.raw.iter().enumerate() {
        for (c, child) in row.iter().enumerate() {
            if *child != Some("边际贡献") {
                continue;
            }
            let matches = headers.merged[r.saturating_sub(3)..r].iter().any(|parent| {
                let label = parent[c]
                    .unwrap_or_default()
                    .replace('(', "（")
                    .replace(')', "）");
                matches!(label.as_str(), "日前偏差" | "日前偏差（较中长期）")
            });
            if matches {
                if found.is_some_and(|old| old != c) {
                    return None;
                }
                found = Some(c);
            }
        }
    }
    found
}

type ProfitRow<'a> = (&'a str, &'a str, &'a Value);

fn plant_profits(
    rows: &[ProfitRow],
    plant: &str,
    units: &[&str],
    column: &str,
) -> Option<Vec<f64>> {
    let short = plant.strip_suffix('厂').unwrap_or(plant);
    let mut seen = vec![false; units.len()];
    let mut values = vec![None; units.len()];
    for &(name, unit, cells) in rows {
        if (name != plant && name != short) || unit == "合计" {
            continue;
        }
        let i = units.iter().position(|&label| label == unit)?;
        if seen[i] {
            return None;
        }
        seen[i] = true;
        let value = cells.get(column)?;
        if value.is_null() {
            continue;
        }
        let amount = value.as_f64().filter(|v| v.abs() < 1e12)?;
        values[i] = Some(amount);
    }
    // Missing values may only follow all the reported units, never split them.
    let count = values.iter().flatten().count();
    values.into_iter().take(count).collect()
}

pub(super) fn strategy_profits(p: &Value) -> R {
    let headers = Headers::read(p)?;
    let mut result = json!({});
    let Some(column) = deviation_column(&headers) else {
        return Ok(result);
    };
    let column = (column + 1).to_string();
    let orders = std::collections::BTreeMap::<&str, Vec<&str>>::deserialize(&p["orders"])?;
    let rows = p["rows"]
        .as_array()
        .ok_or("invalid strategy rows")?
        .iter()
        .map(|row| {
            Ok((
                row[0].as_str().ok_or("invalid plant")?,
                row[1].as_str().ok_or("invalid unit")?,
                &row[2],
            ))
        })
        .collect::<Result<Vec<ProfitRow>, &str>>()?;
    for (plant, units) in orders {
        if let Some(values) = plant_profits(&rows, plant, &units, &column) {
            result[plant] = json!(values);
        }
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn weighted_energy_uses_first_alias_and_skips_only_negligible_energy() {
        let mut p = json!({"grid":[["实时", "", ""],["电量", "电能均价", "电能电价"]],
            "ranges":[], "first_child":1, "values":[[2.0, 999, 20.0],[3.0, 999, 40.0]]});
        assert_eq!(realtime_energy(&p).unwrap(), json!([32.0, 0.16]));
        p["values"][1][2] = Value::Null;
        assert_eq!(realtime_energy(&p).unwrap(), json!([null, null]));
        p["values"][1][0] = json!(1e-10);
        assert_eq!(realtime_energy(&p).unwrap(), json!([20.0, 0.04]));
        p["values"][1] = json!([-2.0, 999, 40.0]);
        assert_eq!(realtime_energy(&p).unwrap(), json!([null, null]));
    }
    #[test]
    fn profits_require_a_unique_column_and_an_unbroken_prefix() {
        let mut p = json!({"grid":[["日前偏差(较中长期)",null],["电量","边际贡献"]],
            "ranges":[[0,0,0,1]],"orders":{"甲厂":["a","b","c"],"乙厂":["x","y"]},
            "rows":[["甲","b",{"2":-2}],["甲厂","a",{"2":0}],["甲","c",{"2":null}],["乙","y",{"2":5}]]});
        assert_eq!(strategy_profits(&p).unwrap(), json!({"甲厂":[0.0,-2.0]}));
        p["rows"][2][1] = json!("b");
        assert_eq!(strategy_profits(&p).unwrap(), json!({}));
        p["rows"][2][1] = json!("c");
        p["grid"][1][0] = json!("边际贡献");
        assert_eq!(strategy_profits(&p).unwrap(), json!({}));
    }
    #[test]
    fn realtime_child_window_and_alias_order() {
        let p = json!({"grid":[["实时","实时",""],["电量","",""],["","电量","电能均价"],["电能电价","电能电价",""]],
            "ranges":[],"values":[null,3,0],"first_child":2,"queries":{"energy":["实时",["电量"],false]},
            "aliases":{"net":["电能电价","电能均价"]}});
        let m = realtime_metrics(&p).unwrap();
        assert_eq!(m["energy"], 3);
        assert_eq!(m["net"], 0);
    }
    #[test]
    fn exact_fee_and_standalone_priority() {
        let mut p = json!({"grid":[["日前出清","当日合计","旧合计","单位：万元"],["电量","电能电费","容量电费","容量电费"]],
            "ranges":[],"values":[2.0,0.5,100.0,0.25],"queries":{"price_energy":["日前出清",["电量"],true],
            "electricity_fee":["当日合计",["电能电费"],true],"capacity_fee":["当日合计",["容量电费"],true]}});
        let m = day_metrics(&p).unwrap();
        assert_eq!(m["capacity_energy_price"], 375.0);
        assert_eq!(m["day_total_energy_price"], 250.0);
        p["grid"][0][2] = json!("当日合计");
        p["values"][2] = Value::Null;
        assert!(day_metrics(&p).unwrap()["capacity_fee"].is_null());
        p["values"][0] = json!(0.0);
        assert!(day_metrics(&p).unwrap()["long_term_energy_price"].is_null());
    }
    #[test]
    fn merged_parent_exact_match_and_three_row_limit() {
        let input = json!({"grid":[["旧日前出清",null,"日前出清"],["","电量",""],["","",""],["","","电量"],["","电费",""]],
            "ranges":[[0,0,0,1]],"queries":[["日前出清",["电量"],false],["日前出清",["电量"],true],["日前出清",["电费"],false]]});
        assert_eq!(columns(&input).unwrap(), json!([2, 3, null]));
    }
}
