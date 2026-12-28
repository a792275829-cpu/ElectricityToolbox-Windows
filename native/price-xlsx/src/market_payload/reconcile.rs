//! Cross-day comparisons. Keep displayed cards and their metadata in Python.
use super::{arr, num, truthy, txt, R};
use serde_json::{json, Value};
use std::collections::HashMap;

fn value(card: &Value) -> Option<f64> {
    let v = &card["value"];
    v.as_f64()
        .or_else(|| v.as_bool().map(|b| u8::from(b) as f64))
}
fn deltas(current: &Value, previous: &Value) -> Value {
    let mut by_label = HashMap::new();
    for card in arr(previous) {
        if !truthy(&card["pending"]) && value(card).is_some() {
            by_label.insert(txt(&card["label"]), card);
        }
    }
    // Missing key preserves an existing delta. A null explicitly clears an
    // incompatible price comparison, even if there is no previous card.
    Value::Array(
        arr(current)
            .iter()
            .map(|card| {
                let label = txt(&card["label"]);
                let price = matches!(label.as_str(), "含中长期电能电价" | "含容量综合电价");
                if !truthy(&card["pending"]) {
                    if let Some(prev) = by_label.get(&label) {
                        if !price
                            || (card["price_basis"] == "day_fee"
                                && prev["price_basis"] == "day_fee")
                        {
                            if let (Some(a), Some(b)) = (value(card), value(prev)) {
                                return json!({"delta":a-b});
                            }
                        }
                    }
                }
                if price {
                    json!({"delta":null})
                } else {
                    json!({})
                }
            })
            .collect(),
    )
}
fn normalized(s: &str) -> String {
    s.split_whitespace()
        .collect::<String>()
        .replace("停备", "备用")
        .trim_end_matches('。')
        .to_owned()
}
fn operations(p: &Value) -> Value {
    const SAME: &str = "与前一日运行方式一致。";
    let table = &p["table"];
    let dates = &p["dates"];
    let embedded = arr(&table["dates"]).get(..2) == Some(arr(dates));
    let rows: Vec<_> = arr(&table["rows"])
        .iter()
        .map(|row| {
            let plant = txt(&row["unit"]);
            let statuses = arr(&row["statuses"]);
            let current = statuses.first().map(txt).unwrap_or_else(|| "—".into());
            let prior = if embedded {
                statuses.get(1).map(txt).unwrap_or_default()
            } else {
                String::new()
            };
            let prior = match prior.as_str() {
                SAME => current.clone(),
                "" | "—" | "无对比数据" => {
                    let saved = &p["previous_operations"][&plant];
                    if truthy(saved) {
                        txt(saved)
                    } else {
                        "—".into()
                    }
                }
                _ => prior,
            };
            let display =
                if current != "—" && prior != "—" && normalized(&current) == normalized(&prior)
                {
                    SAME
                } else {
                    &current
                };
            json!({"unit":plant,"statuses":[display,prior]})
        })
        .collect();
    json!({"dates":dates,"rows":rows})
}
pub(super) fn compare(p: &Value) -> R {
    if arr(&p["dates"]).len() != 2 {
        return Err("运行方式日期不完整".into());
    }
    Ok(json!({"cards":deltas(&p["cards"],&p["previous_cards"]),
        "market":deltas(&p["market"],&p["previous_market"]),"operations":operations(p)}))
}

pub(super) fn totals(p: &Value) -> R {
    let company = arr(&p["cards"])
        .iter()
        .find(|c| c["label"] == "实时出清电量" && !truthy(&c["pending"]))
        .and_then(value);
    let Some(company) = company else {
        return Ok(json!({"missing":true}));
    };
    let mut units = 0.0;
    for row in p["units"].as_array().ok_or("缺少机组电量")? {
        units += num(row).ok_or("机组实时出清电量无效")?;
    }
    if !units.is_finite() {
        return Err("实时出清电量汇总超出范围".into());
    }
    Ok(json!({"company":company,"units":units,"mismatch":(units-company).abs()>1.0}))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn threshold_is_strict_and_first_non_pending_total_wins() {
        let mut p = json!({"cards":[{"label":"实时出清电量","pending":true,"value":0},
            {"label":"实时出清电量","value":5}],"units":[2,4]});
        assert_eq!(totals(&p).unwrap()["mismatch"], false);
        p["units"][1] = json!(4.001);
        assert_eq!(totals(&p).unwrap()["mismatch"], true);
    }
}
