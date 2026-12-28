//! One projection of the report sheet supplies both the chart and appendix bounds.
use super::{arr, num, txt, R};
use serde_json::{json, Value};

fn hour(value: &str) -> Option<usize> {
    let mut parts = value.trim().split(':');
    let h = parts.next()?;
    let m = parts.next()?;
    if h.len() > 2
        || m.len() != 2
        || !h.bytes().chain(m.bytes()).all(|b| b.is_ascii_digit())
        || m.parse::<u8>().ok()? > 59
        || !matches!(parts.next(), None | Some("00"))
        || parts.next().is_some()
    {
        return None;
    }
    h.parse::<usize>().ok().filter(|h| *h < 24)
}

pub(super) fn compute(p: &Value) -> R {
    // A labels, optional date fallback, formatted title kind, any A:Q, B and C.
    let mut rows = [&Value::Null; 541];
    let mut hours = [None; 24];
    for row in arr(&p["rows"]) {
        let i = row[0]
            .as_u64()
            .filter(|n| (1..=540).contains(n))
            .ok_or("无效的日报行号")? as usize;
        rows[i] = row;
        if i <= 300 {
            if let Some(h) = hour(&txt(&row[1])) {
                hours[h].get_or_insert(i);
            }
        }
    }
    let first = hours.iter().flatten().min().copied().unwrap_or(68);
    let title = |start: usize, end: usize, kind: i32| {
        (start..=end)
            .find(|&i| rows[i][3] == kind)
            .or_else(|| (start..=end).find(|&i| rows[i][2] == true))
    };
    let day = title(5, first - 1, 1).unwrap_or(6);
    let mut last = hours.iter().flatten().max().copied().unwrap_or(day + 60);
    if txt(&rows[last + 1][1]).trim() == "合计" {
        last += 1
    }
    last = last.max(day + 60);
    let paragraph = (last + 1..=last + 100).find(|&i| txt(&rows[i][1]).contains("实时市场简析"));
    let rt = match paragraph {
        Some(row) => title(row + 1, row + 12, 2),
        None => title(last + 1, last + 20, 2),
    }
    .unwrap_or(68);
    let mut end = rt + 16;
    for (i, row) in rows.iter().enumerate().skip(rt).take(61) {
        if row[4] == true {
            end = end.max(i)
        } else if i >= rt + 5 {
            break;
        }
    }
    let label = |i: usize| {
        txt(&rows[i][1])
            .chars()
            .filter(|c| !c.is_whitespace() && !matches!(*c, '\u{1c}'..='\u{1f}'))
            .collect::<String>()
    };
    let day_summary = (1..=80)
        .find_map(|i| match label(i).as_str() {
            "新能源" => Some(None),
            "分公司火电" | "分公司" | "火电机组合计" => Some(Some(i)),
            _ => None,
        })
        .flatten();
    let realtime_summary =
        (rt..=end).find(|&i| matches!(label(i).as_str(), "分公司火电" | "分公司"));
    let unique_row = |target| {
        let mut matches = (rt..=end).filter(|&i| label(i) == target);
        let row = matches.next()?;
        matches.next().is_none().then_some(row)
    };
    let energy_rows = unique_row("分公司火电").zip(unique_row("分公司新能源"));
    let mut energy = hours.map(|i| i.and_then(|n| num(&rows[n][5])));
    let mut price = hours.map(|i| i.and_then(|n| num(&rows[n][6])));
    let ready = energy.iter().flatten().any(|n| n.abs() > 1e-9);
    if !ready {
        energy.fill(None);
        price.fill(None)
    }
    Ok(
        json!({"ranges":[format!("A{day}:Q{last}"),format!("A{rt}:Q{end}")],
        "day_summary":day_summary, "realtime_summary":realtime_summary,
        "realtime_energy_rows":energy_rows,
        "series":{"labels":(0..24).map(|h|format!("{h}:00")).collect::<Vec<_>>(),
        "energy":energy,"price":price,"ready":ready}}),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn independent_summary_boundaries() {
        let input = json!({"rows":[[6,"新能源"],[7,"分公司"],[68,"火电机组合计"],[70,"分 公\n司火电"],[71,"分公司"]]});
        let v = compute(&input).unwrap();
        assert!(v["day_summary"].is_null());
        assert_eq!(v["realtime_summary"], 70);
    }
    #[test]
    fn duplicates_and_last_possible_title() {
        let v = compute(
            &json!({"rows":[[299,"",true,1,true],[300,"1:00",false,0,true,1,2],
          [459,"实时市场简析",false,0,true],[471,"",true,2,true]]}),
        )
        .unwrap();
        assert_eq!(v["ranges"], json!(["A299:Q359", "A471:Q487"]));
        assert_eq!(hour("23:59:00"), Some(23));
        assert_eq!(hour("24:00"), None);
        assert_eq!(hour("9:00:02"), None);
    }
}
