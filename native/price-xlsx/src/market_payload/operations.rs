use super::{
    clearing::{recap_number, recap_result},
    R,
};
use regex::Regex;
use serde::Deserialize;
use serde_json::{json, Map, Value};
use std::collections::BTreeMap;
use std::sync::LazyLock;

const PLANTS: [&str; 4] = ["汕头厂", "海门厂", "东莞厂", "清远厂"];
const LEGACY: [(usize, &[&str]); 4] = [
    (15, &["#1", "#2", "#3"]),
    (20, &["#1", "#2", "#3", "#4", "#5", "#6"]),
    (26, &["一", "二", "三", "四"]),
    (32, &["一", "二"]),
];
const SET_NUMBERS: [char; 10] = ['一', '二', '三', '四', '五', '六', '七', '八', '九', '十'];
static UNIT_NUMBER: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"#[\s\x1c-\x1f]*\d+").expect("valid unit pattern"));

pub(super) fn compute(p: &Value) -> R {
    let rows = Vec::<[&str; 3]>::deserialize(&p["rows"])?;
    if rows.len() > 150 {
        return Err("too many report operation rows".into());
    }
    let mut active = None;
    let mut plants: [Vec<(String, &str)>; 4] = Default::default();
    let mut labeled_plants = [false; PLANTS.len()];
    for [plant, label, status] in rows.iter().copied() {
        if !plant.is_empty() {
            active = PLANTS
                .iter()
                .position(|&name| name == plant || name.strip_suffix('厂') == Some(plant));
            if let Some(i) = active {
                labeled_plants[i] = true;
            }
        }
        let Some(i) = active else { continue };
        if matches!(label, "" | "合计" | "约束情况") || status.is_empty() {
            continue;
        }
        let unit = if i >= 2 {
            let index = plants[i].len();
            SET_NUMBERS
                .get(index)
                .map_or_else(|| (index + 1).to_string(), char::to_string)
        } else if let Some(number) = UNIT_NUMBER.find(label) {
            number.as_str().replace(' ', "")
        } else {
            label.replace("机组", "")
        };
        plants[i].push((unit, status));
    }

    let mut result = Map::new();
    for (i, mut units) in plants.into_iter().enumerate() {
        if units.is_empty() {
            let (first, legacy_units) = LEGACY[i];
            for (index, unit) in legacy_units.iter().enumerate() {
                if let Some([_, _, status]) = rows.get(first - 1 + index) {
                    if !status.is_empty() {
                        units.push((unit.to_string(), status));
                    }
                }
            }
        }
        if PLANTS[i] == "汕头厂" && labeled_plants[i] {
            let defaults: Vec<_> = [("#1", "1", "１"), ("#2", "2", "２")]
                .into_iter()
                .filter(|(_, digit, fullwidth)| {
                    !units.iter().any(|(reported, _)| {
                        reported.strip_prefix('#').is_some_and(|number| {
                            let number = number.trim_start_matches(|c: char| {
                                c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}')
                            });
                            number == *digit || number == *fullwidth
                        })
                    })
                })
                .map(|(unit, _, _)| (unit.to_string(), "应急备用"))
                .collect();
            units.splice(..0, defaults);
        }
        if units.is_empty() {
            continue;
        }
        let mut statuses: Vec<(&str, Vec<String>)> = Vec::new();
        for (unit, status) in units {
            if let Some((_, group)) = statuses.iter_mut().find(|(key, _)| *key == status) {
                group.push(unit);
            } else {
                statuses.push((status, vec![unit]));
            }
        }
        let suffix = if i >= 2 { "套机组" } else { "机组" };
        let phrases: Vec<_> = statuses
            .into_iter()
            .map(|(status, units)| format!("{}{suffix}{status}", units.join("、")))
            .collect();
        result.insert(PLANTS[i].into(), format!("{}。", phrases.join("；")).into());
    }
    Ok(Value::Object(result))
}

pub(super) fn must_run_capacity(p: &Value) -> R {
    let cells = Vec::<(usize, usize, Value)>::deserialize(&p["cells"])?;
    let grid: BTreeMap<_, _> = cells.into_iter().map(|(r, c, v)| ((r, c), v)).collect();
    if grid
        .keys()
        .any(|&(row, col)| !(1..=200).contains(&row) || !(1..=50).contains(&col))
    {
        return Err("invalid must-run capacity coordinates".into());
    }
    let label = grid.iter().find(|(_, value)| {
        value.as_str().is_some_and(|raw| {
            let normalized: String = raw
                .chars()
                .filter(|c| !c.is_whitespace() && !matches!(*c, '\u{1c}'..='\u{1f}'))
                .collect();
            matches!(normalized.as_str(), "必开总容量" | "必开机组容量")
        })
    });
    let capacity = label.and_then(|(&(row, col), _)| {
        (col + 1..=col + 3)
            .filter_map(|c| recap_number(grid.get(&(row, c))?))
            .find(|n| *n >= 0.0)
            .map(|mw| mw / 10.0)
    });
    Ok(json!({"capacity": recap_result(capacity)}))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn group_order_and_legacy_status_are_per_plant() {
        let mut rows = vec![["", "", ""]; 33];
        rows[0][0] = "汕头";
        rows[1] = ["", "井号 # 3机组", "备用"];
        rows[2] = ["", "#1机组", "运行"];
        rows[3] = ["", "#2机组", "备用"];
        rows[4] = ["其他", "#4机组", "运行"];
        rows[14][2] = "停机";
        rows[24][2] = "调试";
        rows[25][2] = "运行";
        let result = compute(&json!({"rows": rows})).unwrap();
        assert_eq!(result["汕头厂"], "#3、#2机组备用；#1机组运行。");
        assert_eq!(result["海门厂"], "#6机组调试。");
        assert_eq!(result["东莞厂"], "一套机组运行。");
        assert!(result.get("清远厂").is_none());
    }

    #[test]
    fn first_label_blocks_fallback_to_later_capacity() {
        let mut payload = json!({"cells":[[2,2,"必开机组容量"],[2,3,1250],[1,6,"必 开\n总容量"],
            [1,7,-1],[1,10,800]]});
        assert_eq!(
            must_run_capacity(&payload).unwrap(),
            json!({"capacity":null})
        );
        payload["cells"][4][1] = json!(9);
        assert_eq!(
            must_run_capacity(&payload).unwrap(),
            json!({"capacity":80.0})
        );
    }
}
