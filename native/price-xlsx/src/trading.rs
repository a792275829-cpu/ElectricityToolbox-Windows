//! Bulk trading parsing and analysis. Python retains the document rendering layer.
use calamine::{open_workbook, Data, Reader as CalamineReader, Xlsx};
use quick_xml::{events::Event, Reader as XmlReader};
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::error::Error;
use std::fs::File;
use std::io::Read;
use zip::ZipArchive;
type Result<T> = std::result::Result<T, Box<dyn Error>>;
const THERMAL: [&str; 3] = ["汕头", "海门", "东莞"];
const RENEWABLE: [&str; 3] = ["海风", "鮀莲", "归湖"];
const TYPES: [&str; 4] = [
    "高价欠发亏损",
    "高价超发收益",
    "低价欠发收益",
    "低价超发亏损",
];
thread_local! { static COMPENSATED_SUM: std::cell::Cell<bool> = const { std::cell::Cell::new(true) }; }
fn py_sum(values: impl Iterator<Item = f64>) -> f64 {
    if !COMPENSATED_SUM.with(|mode| mode.get()) {
        return values.sum();
    }
    let (mut hi, mut lo) = (0.0_f64, 0.0_f64);
    for value in values {
        let t = hi + value;
        lo += if hi.abs() >= value.abs() {
            (hi - t) + value
        } else {
            (value - t) + hi
        };
        hi = t;
    }
    if lo != 0.0 && lo.is_finite() {
        hi + lo
    } else {
        hi
    }
}
fn n(v: &Value) -> f64 {
    v.as_f64().filter(|x| x.is_finite()).unwrap_or(0.)
}
fn nv(v: &Value) -> Value {
    v.as_f64()
        .filter(|x| x.is_finite())
        .map_or(Value::Null, Value::from)
}
fn text(v: &Value) -> String {
    match v {
        Value::Null => "None".into(),
        Value::String(s) => s.clone(),
        _ => v.to_string(),
    }
}
fn label(v: &Value) -> String {
    if v.is_null() || v == false || v == 0 || v == "" {
        String::new()
    } else {
        text(v)
    }
}
fn cell(rows: &Value, r: usize, c: usize) -> &Value {
    rows.get(r - 1)
        .and_then(|x| x.get(c - 1))
        .unwrap_or(&Value::Null)
}
fn field(v: &Value, k: &str) -> f64 {
    n(&v[k])
}
fn list(v: &Value) -> &[Value] {
    v.as_array().map(Vec::as_slice).unwrap_or(&[])
}
fn merge(segments: &Value) -> Value {
    let mut out: Vec<Value> = Vec::new();
    for s in list(segments) {
        if let Some(last) = out.last_mut() {
            if (field(last, "price") - field(s, "price")).abs() < 1e-9
                && (field(last, "end") - field(s, "start")).abs() < 1e-9
            {
                last["end"] = s["end"].clone();
                last["source_count"] = json!(last["source_count"].as_u64().unwrap() + 1);
                continue;
            }
        }
        let mut copy = s.clone();
        copy["source_count"] = json!(1);
        out.push(copy);
    }
    json!(out)
}
fn classify(item: &Value, mode: &str) -> Value {
    let hi = if mode == "dayahead_vs_ml" && !item["cost"].is_null() && field(item, "cost") != 0. {
        field(item, "da_price") - field(item, "cost")
    } else {
        field(item, "price_diff")
    };
    let dev = field(item, "dev");
    json!(if dev == 0. {
        "平价平量"
    } else {
        TYPES[if hi >= 0. {
            if dev < 0. {
                0
            } else {
                1
            }
        } else if dev < 0. {
            2
        } else {
            3
        }]
    })
}
fn fmt(x: f64) -> String {
    if !x.is_finite() {
        return x.to_string();
    }
    let raw = format!("{:.2}", x);
    let Some((a, b)) = raw.split_once('.') else {
        return raw;
    };
    let (sign, digits) = if a.starts_with('-') {
        ("-", &a[1..])
    } else {
        ("", a)
    };
    let mut out = String::from(sign);
    for (i, c) in digits.chars().enumerate() {
        if i > 0 && (digits.len() - i) % 3 == 0 {
            out.push(',');
        }
        out.push(c);
    }
    format!("{}.{}", out, b)
}
fn offer(card: &Value, mwh: f64, price: f64) -> Result<Value> {
    if card.is_null() {
        return Ok(
            json!({"range":{"lower":null,"upper":null,"label":"-","usable":false},"evaluation":[null,null],"direction":null}),
        );
    }
    if mwh.abs() <= 0.05 {
        return Ok(
            json!({"range":{"lower":0.,"upper":0.,"label":"0","usable":true},"evaluation":[0.,"停机"],"direction":"停机"}),
        );
    }
    if 1. - field(card, "plant_rate") == 0. {
        return Err("float division by zero".into());
    }
    let output = mwh / (1. - field(card, "plant_rate"));
    let segments = list(&card["segments"]);
    if segments.is_empty() {
        return Ok(
            json!({"range":{"lower":null,"upper":null,"label":"-","usable":false},"evaluation":[output,"无报价单"],"direction":"-"}),
        );
    }
    let mut lower = field(&segments[0], "start");
    let mut upper: Option<f64> = None;
    let mut failures = Vec::new();
    let mut direction = "正常";
    if output + 0.05 < lower {
        failures.push(format!("机端应≥{}MW", fmt(lower)));
        direction = "偏低";
    }
    for s in segments {
        let p = field(s, "price");
        let start = field(s, "start");
        let end = field(s, "end");
        if price < p {
            upper = Some(upper.map_or(start, |u| u.min(start)));
        } else if (price - p).abs() <= 0.05 {
            lower = lower.max(start);
            upper = Some(upper.map_or(end, |u| u.min(end)));
        } else {
            lower = lower.max(end);
        }
        if price < p && output > start + 0.05 {
            failures.push(format!("价<{}时机组出力应≤{}MW", fmt(p), fmt(start)));
        } else if (price - p).abs() <= 0.05 && (output + 0.05 < start || output > end + 0.05) {
            failures.push(format!(
                "价={}时机组出力应在{}-{}MW",
                fmt(p),
                fmt(start),
                fmt(end)
            ));
        } else if price > p && output + 0.05 < end {
            failures.push(format!("价>{}时机组出力应≥{}MW", fmt(p), fmt(end)));
        }
        if direction == "正常" {
            if price < p && output > start + 0.05 {
                direction = "偏高";
            } else if (price - p).abs() <= 0.05 {
                if output + 0.05 < start {
                    direction = "偏低";
                } else if output > end + 0.05 {
                    direction = "偏高";
                }
            } else if price > p && output + 0.05 < end {
                direction = "偏低";
            }
        }
    }
    let usable = upper.is_none_or(|u| lower <= u + 0.05);
    let range = if !usable {
        "无有效范围".into()
    } else if let Some(u) = upper {
        format!("{}-{}MW", fmt(lower), fmt(u))
    } else {
        format!(">={}MW", fmt(lower))
    };
    let evaluation = if failures.is_empty() {
        "匹配".into()
    } else {
        format!("不匹配：{}", failures.join("；"))
    };
    Ok(
        json!({"range":{"lower":lower,"upper":upper,"label":range,"usable":usable},"evaluation":[output,evaluation],"direction":direction}),
    )
}
fn pair(s: &str) -> String {
    let normalized = s.replace(',', "、");
    match normalized.as_str() {
        "#1、" => "#1、#2".into(),
        "#3、" => "#3、#4".into(),
        "#5、" => "#5、#6".into(),
        "#7、" => "#7、#8".into(),
        _ => normalized,
    }
}
/// Index summary and unit labels in the thermal/renewable 快报 blocks.
fn brief_row_index(rows: &Value) -> Result<BTreeMap<String, usize>> {
    let mut result = BTreeMap::new();
    let mut plant = String::new();
    let mut renewable = false;
    for r in 1..=list(rows).len().min(80) {
        let l: String = label(cell(rows, r, 1)).chars().filter(|c| !c.is_whitespace()).collect();
        let u: String = label(cell(rows, r, 2)).chars().filter(|c| !c.is_whitespace()).collect();
        if l.starts_with("备注") || l.starts_with("日前简析") || l.starts_with("实时简析") || l == "时刻" {
            break;
        }
        if l == "新能源" {
            renewable = true;
            plant.clear();
            continue;
        }
        let numeric_unit = u.strip_prefix('#').and_then(|v| v.strip_suffix("机组"))
            .map(|v| !v.is_empty() && v.chars().all(|c| c.is_ascii_digit())).unwrap_or(false);
        let key = if l == "分公司" {
            if renewable { "分公司新能源".to_owned() } else { "分公司火电".to_owned() }
        } else if !renewable && ["汕头", "海门", "东莞", "清远"].contains(&l.as_str()) {
            plant = l.clone();
            l
        } else if !renewable && l.is_empty() && !plant.is_empty()
            && (numeric_unit || ["一套机组", "二套机组", "三套机组", "四套机组"].contains(&u.as_str())) {
            format!("{plant}{u}")
        } else if ["汕头海风", "海上风电", "鮀莲光伏", "鮀莲", "归湖光伏", "归湖"].contains(&l.as_str()) {
            l
        } else {
            continue;
        };
        if result.insert(key.clone(), r).is_some() {
            return Err(format!("快报汇总区存在重复标签：{key}").into());
        }
    }
    Ok(result)
}

fn summary_parse_report(sheets: &Value) -> Result<Value> {
    let names = [
        "分公司火电",
        "汕头",
        "汕头#1机组",
        "汕头#2机组",
        "汕头#3机组",
        "海门",
        "海门#1机组",
        "海门#2机组",
        "海门#3机组",
        "海门#4机组",
        "东莞",
    ];
    let legacy = [4, 5, 8, 9, 10, 13, 16, 17, 18, 19, 21];
    let modern = [10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20];
    let mut brief_rows = [7, 8, 9, 10, 11, 13, 14, 15, 16, 17, 19];
    let old = sheets.get("日前").is_some();
    let ws = if old {
        &sheets["日前"]
    } else {
        &sheets["新"]
    };
    if !old
        && !(matches!(cell(ws, 8, 1).as_str(), Some("火电" | "南方分公司"))
            && cell(ws, 8, 4) == "中长期"
            && cell(ws, 8, 7) == "日前出清")
    {
        return Err(format!(
            "未找到可识别的交易汇总页（旧版‘日前’或新版‘新’）。当前工作表：{}",
            sheets
                .as_object()
                .map(|o| o.keys().cloned().collect::<Vec<_>>().join("、"))
                .unwrap_or_default()
        )
        .into());
    }
    if !old && sheets.get("快报").is_none() {
        return Err("新版交易汇总页需要配套的‘快报’工作表。".into());
    }
    let mut rows = if old { legacy } else { modern };
    // 海门 #5/#6 号机为可选机组：(名称, 汇总页行, 快报行)；快报行 0 表示缺行豁免。
    let mut extra_rows: Vec<(String, usize, usize)> = Vec::new();
    if !old && cell(ws, 8, 1) == "南方分公司" {
        let mut found = BTreeMap::new();
        let mut plant = String::new();
        for row in 10..61 {
            let l = label(cell(ws, row, 1)).trim().to_owned();
            let u = label(cell(ws, row, 2)).trim().to_owned();
            if ["新能源", "备注：", "备注:"].contains(&l.as_str()) {
                break;
            }
            let name = if l == "火电机组合计" {
                "分公司火电".into()
            } else if THERMAL.contains(&l.as_str()) {
                plant = l.clone();
                l
            } else if l.is_empty()
                && ["汕头", "海门"].contains(&plant.as_str())
                && ["#1机组", "#2机组", "#3机组", "#4机组", "#5机组", "#6机组"].contains(&u.as_str())
            {
                format!("{}{}", plant, u)
            } else {
                continue;
            };
            if found.insert(name.clone(), row).is_some() {
                return Err(format!("新版交易汇总页存在重复标签：{}", name).into());
            }
        }
        let mut missing = Vec::new();
        for (i, name) in names.iter().enumerate() {
            if let Some(row) = found.get(*name) {
                rows[i] = *row;
            } else {
                missing.push(*name);
            }
        }
        if !missing.is_empty() {
            missing.sort();
            return Err(format!("新版交易汇总页缺少标签：{}", missing.join("、")).into());
        }
        let indexed = brief_row_index(&sheets["快报"])?;
        for (i, name) in names.iter().enumerate() {
            brief_rows[i] = *indexed.get(*name)
                .ok_or_else(|| format!("快报汇总区缺少标签：{name}"))?;
        }
        for extra in ["海门#5机组", "海门#6机组"] {
            if let Some(row) = found.get(extra) {
                extra_rows.push((extra.to_string(), *row, indexed.get(extra).copied().unwrap_or(0)));
            }
        }
    }
    let mut out = Map::new();
    for (i, name) in names.iter().enumerate() {
        let r = rows[i];
        let b = brief_rows[i];
        let brief = &sheets["快报"];
        out.insert(name.to_string(),if old{json!({"capacity_10mw":nv(cell(ws,r,3)),"cost":cell(ws,r,4),"load_rate":cell(ws,r,5),"da_mwh":n(cell(ws,r,6))*10.,"da_price":n(cell(ws,r,7)),"ml_mwh":n(cell(ws,r,8))*10.,"dev_mwh":n(cell(ws,r,9))*10.,"dev_price":nv(cell(ws,r,10)),"profit_wanyuan":n(cell(ws,r,11))})}else{json!({"capacity_10mw":nv(cell(brief,b,3)),"cost":cell(ws,r,3),"load_rate":nv(cell(brief,b,11)),"da_mwh":n(cell(ws,r,7))*10.,"da_price":n(cell(ws,r,8)),"ml_mwh":n(cell(ws,r,4))*10.,"dev_mwh":n(cell(ws,r,9))*10.,"dev_price":nv(cell(ws,r,10)),"profit_wanyuan":n(cell(ws,r,11))})});
    }
    for (name, r, b) in &extra_rows {
        let brief = &sheets["快报"];
        let capacity = if *b > 0 { nv(cell(brief, *b, 3)) } else { Value::Null };
        let load_rate = if *b > 0 { nv(cell(brief, *b, 11)) } else { Value::Null };
        out.insert(name.clone(), json!({
            "capacity_10mw": capacity,
            "cost": cell(ws, *r, 3),
            "load_rate": load_rate,
            "da_mwh": n(cell(ws, *r, 7)) * 10.,
            "da_price": n(cell(ws, *r, 8)),
            "ml_mwh": n(cell(ws, *r, 4)) * 10.,
            "dev_mwh": n(cell(ws, *r, 9)) * 10.,
            "dev_price": nv(cell(ws, *r, 10)),
            "profit_wanyuan": n(cell(ws, *r, 11))
        }));
    }
    Ok(Value::Object(out))
}
fn parse_offers(rows: &Value) -> Value {
    let mut cards = Map::new();
    for i in 1..=list(rows).len() {
        let label = cell(rows, i, 1);
        let Some(l) = label.as_str() else {
            continue;
        };
        let unit = if l.starts_with("东莞一套") {
            "东莞#1、#2机组"
        } else if l.starts_with("东莞二套") {
            "东莞#3、#4机组"
        } else if l.starts_with("东莞三套") {
            "东莞#5、#6机组"
        } else if l.starts_with("东莞四套") {
            "东莞#7、#8机组"
        } else if l.ends_with("机组") {
            l
        } else {
            continue;
        };
        if !THERMAL.iter().any(|p| unit.starts_with(p)) {
            continue;
        }
        let mut rate = Value::Null;
        let mut segments = Vec::new();
        for offset in 1..16 {
            if i + offset > list(rows).len() {
                break;
            }
            if cell(rows, i + offset, 17) == "厂用电率" {
                rate = nv(cell(rows, i + offset, 18));
            }
            if cell(rows, i + offset, 17) == "段号" {
                for r in i + offset + 1..=(i + offset + 10).min(i + 25).min(list(rows).len()) {
                    let (s, e, p) = (
                        nv(cell(rows, r, 18)),
                        nv(cell(rows, r, 19)),
                        nv(cell(rows, r, 20)),
                    );
                    if !s.is_null() && !e.is_null() && !p.is_null() {
                        segments.push(json!({"start":s,"end":e,"price":p}));
                    }
                }
                break;
            }
        }
        if !rate.is_null() {
            cards.insert(
                unit.into(),
                json!({"plant_rate":rate,"segments":merge(&json!(segments))}),
            );
        }
    }
    Value::Object(cards)
}
fn point(
    time: Value,
    ml: f64,
    ml_price: f64,
    da: f64,
    da_price: f64,
    rt: f64,
    rt_price: f64,
    cost: Option<f64>,
    dev: Option<f64>,
    horizontal: bool,
) -> Value {
    let d = dev.unwrap_or(da - ml);
    let diff = if horizontal { 0. } else { da_price - ml_price };
    let profit = if horizontal {
        0.
    } else {
        d * (da_price - cost.unwrap_or(ml_price)) / 10000.
    };
    let mut v = json!({"time":time,"ml":ml,"ml_price":ml_price,"da":da,"da_price":da_price,"rt":rt,"rt_price":rt_price,"dev_ml":if horizontal{0.}else{d},"price_diff_ml":diff,"profit_ml":profit});
    if let Some(c) = cost {
        v["cost"] = json!(c);
    }
    v
}
fn parse_blocks(rows: &Value, company: &str) -> Value {
    let mut blocks = Map::new();
    let mut order: Vec<String> = Vec::new();
    if (1..22).any(|c| {
        cell(rows, 2, c)
            .as_str()
            .is_some_and(|s| s.contains("实时电量"))
    }) {
        for c in (2..18).step_by(4) {
            let Some(l) = cell(rows, 1, c).as_str() else {
                continue;
            };
            if l.contains("合计") {
                continue;
            }
            let clean = l.trim();
            let unit = if clean.starts_with('#') {
                format!("{}{}机组", company, pair(&clean.replace("机组", "")))
            } else {
                format!("{}#{}机组", company, clean.chars().next().unwrap_or(' '))
            };
            let data: Vec<_> = (3..27)
                .map(|r| {
                    point(
                        json!(if cell(rows, r, 1)["__toolbox_cell_type"] == "time" {
                            format!("{}:00", cell(rows, r, 1)["hour"].as_u64().unwrap_or(0))
                        } else {
                            text(cell(rows, r, 1))
                        }),
                        0.,
                        0.,
                        n(cell(rows, r, c)),
                        n(cell(rows, r, c + 1)),
                        n(cell(rows, r, c + 2)),
                        n(cell(rows, r, c + 3)),
                        Some(0.),
                        Some(0.),
                        true,
                    )
                })
                .collect();
            if !blocks.contains_key(&unit) {
                order.push(unit.clone());
            }
            blocks.insert(unit, json!(data));
        }
    }
    for i in 1..=list(rows).len().saturating_sub(30) {
        let Some(l) = cell(rows, i, 1).as_str() else {
            continue;
        };
        let clean = l.trim();
        if !(["1号机", "2号机", "3号机", "4号机", "5号机", "6号机"].contains(&clean)
            || (clean.starts_with('#') && clean.contains("机组")))
        {
            continue;
        }
        let mut data = Vec::new();
        for off in 3..27 {
            let r = i + off;
            let time = cell(rows, r, 1);
            if !time.as_str().is_some_and(|s| s.contains(':')) {
                break;
            }
            data.push(point(
                time.clone(),
                n(cell(rows, r, 2)),
                n(cell(rows, r, 3)),
                n(cell(rows, r, 5)),
                n(cell(rows, r, 6)),
                n(cell(rows, r, 7)),
                n(cell(rows, r, 8)),
                Some(n(cell(rows, r, 10))),
                cell(rows, r, 11).as_f64(),
                false,
            ));
        }
        if data.len() == 24 {
            let unit = if clean.ends_with("号机") {
                format!("{}#{}机组", company, clean.chars().next().unwrap())
            } else {
                format!("{}{}", company, clean)
            };
            if !blocks.contains_key(&unit) {
                order.push(unit.clone());
            }
            blocks.insert(unit, json!(data));
        }
    }
    json!({"hourly":blocks,"unit_order":order})
}
fn aggregate(data: &Value) -> Value {
    let sum = |key: &str| py_sum(list(data).iter().map(|p| field(p, key)));
    let (da, rt, ml) = (sum("da"), sum("rt"), sum("ml"));
    let avg = |q: &str, p: &str, total: f64| {
        if total == 0. {
            0.
        } else {
            py_sum(list(data).iter().map(|v| field(v, q) * field(v, p))) / total
        }
    };
    let profit = sum("profit_ml");
    let profit_rt = py_sum(list(data).iter().map(|p| {
        (field(p, "rt") - field(p, "da")) * (field(p, "rt_price") - field(p, "da_price")) / 10000.
    }));
    json!({"da_mwh":da,"da_price":avg("da","da_price",da),"rt_mwh":rt,"rt_price_avg":avg("rt","rt_price",rt),"ml_mwh":ml,"ml_price_avg":avg("ml","ml_price",ml),"dev_mwh":da-ml,"dev_ml_mwh":da-ml,"profit_wanyuan":profit,"profit_ml_wanyuan":profit,"dev_rt_mwh":rt-da,"profit_rt_wanyuan":profit_rt,"load_rate":null})
}
fn parse_renewables(sheets: &Value) -> (Value, Value) {
    let mut hourly = Map::new();
    let mut summaries = Map::new();
    for unit in RENEWABLE {
        let rows = &sheets[unit];
        let mut data = Vec::new();
        for r in 4..28 {
            let t = cell(rows, r, 1);
            if !t.as_str().is_some_and(|s| s.contains(':')) {
                continue;
            }
            data.push(point(
                t.clone(),
                n(cell(rows, r, 12)),
                n(cell(rows, r, 13)),
                n(cell(rows, r, 2)),
                n(cell(rows, r, 3)),
                n(cell(rows, r, 4)),
                n(cell(rows, r, 5)),
                None,
                None,
                false,
            ));
        }
        let data = json!(data);
        let mut summary = aggregate(&data);
        summary["full_price"] = nv(cell(rows, 28, 31));
        hourly.insert(unit.into(), data);
        summaries.insert(unit.into(), summary);
    }
    (Value::Object(hourly), Value::Object(summaries))
}
fn report(payload: &Value) -> Result<Value> {
    let sheets = &payload["sheets"];
    let mut summary = summary_parse_report(sheets)?;
    let cards = parse_offers(&sheets["运行补偿"]);
    for name in ["运行补偿", "汕头", "海门", "东莞", "海风", "鮀莲", "归湖"] {
        if sheets.get(name).is_none() {
            return Err(format!("Worksheet {} does not exist.", name).into());
        }
    }
    let mut hourly = Map::new();
    let mut unit_order = Vec::new();
    for plant in THERMAL {
        let blocks = parse_blocks(&sheets[plant], plant);
        hourly.extend(blocks["hourly"].as_object().unwrap().clone());
        unit_order.extend(list(&blocks["unit_order"]).iter().cloned());
    }
    unit_order.extend(RENEWABLE.iter().map(|u| json!(u)));
    let (rh, rs) = parse_renewables(sheets);
    hourly.extend(rh.as_object().unwrap().clone());
    summary
        .as_object_mut()
        .unwrap()
        .extend(rs.as_object().unwrap().clone());
    let mode = if hourly
        .values()
        .flat_map(list)
        .any(|p| field(p, "rt").abs() > 1e-6 || field(p, "rt_price").abs() > 1e-6)
    {
        "realtime_vs_dayahead"
    } else {
        "dayahead_vs_ml"
    };
    for units in payload["companies"]
        .as_object()
        .into_iter()
        .flat_map(|m| m.values())
    {
        for unit in list(units) {
            let Some(name) = unit.as_str() else {
                continue;
            };
            if RENEWABLE.contains(&name) {
                continue;
            }
            if let Some(data) = hourly.get(name) {
                let agg = aggregate(data);
                let mut base = summary[name].as_object().cloned().unwrap_or_default();
                base.extend(agg.as_object().unwrap().clone());
                summary[name] = Value::Object(base);
            }
        }
    }
    Ok(
        json!({"summary":summary,"hourly":hourly,"offer_cards":cards,"compare_mode":mode,"unit_order":unit_order}),
    )
}
fn numeric(cell: &Value) -> Result<Value> {
    let v = &cell["value"];
    let mut format = cell["number_format"]
        .as_str()
        .filter(|s| !s.is_empty())
        .unwrap_or("General")
        .to_string();
    let value = if let Some(x) = v.as_f64() {
        x
    } else if let Some(b) = v.as_bool() {
        if b {
            1.
        } else {
            0.
        }
    } else {
        let s = v.as_str().unwrap_or("").replace(',', "").trim().to_string();
        if s.is_empty() {
            return Err("数值为空".into());
        }
        if format == "General" {
            if let Some((_, decimal)) = s.split_once('.') {
                if !decimal.is_empty() && decimal.chars().all(|c| c.is_ascii_digit()) {
                    format = format!("0.{}", "0".repeat(decimal.len()));
                }
            }
        }
        s.parse::<f64>()?
    };
    if !value.is_finite() {
        return Err("数值必须有限".into());
    }
    Ok(json!({"value":value,"number_format":format}))
}
fn summary_parse(payload: &Value) -> Result<Value> {
    let mut out = Vec::new();
    for sheet in list(&payload["sheets"]) {
        let rows = &sheet["rows"];
        let header = list(rows).first().map(list).unwrap_or(&[]);
        let find = |keyword: &str| {
            header
                .iter()
                .position(|c| label(&c["value"]).trim().contains(keyword))
        };
        let (Some(tc), Some(ec), Some(pc)) = (
            find("时刻"),
            find("电量"),
            find("结算电价").or_else(|| find("出清电价")),
        ) else {
            continue;
        };
        let mut by_hour: BTreeMap<String, (Value, Value)> = BTreeMap::new();
        for row in list(rows).iter().skip(1) {
            let raw = label(&row.get(tc).unwrap_or(&Value::Null)["value"])
                .trim()
                .to_string();
            let slot = if let Some((h, m)) = raw.split_once(':') {
                if !h.is_empty() && h.chars().all(|c| c.is_ascii_digit()) {
                    format!(
                        "{:02}:{}",
                        h.parse::<u32>()?,
                        m.chars().take(2).collect::<String>()
                    )
                } else {
                    raw
                }
            } else {
                raw
            };
            if !(0..24).any(|h| slot == format!("{:02}:00", h)) {
                continue;
            }
            let energy = numeric(row.get(ec).unwrap_or(&Value::Null));
            let price = numeric(row.get(pc).unwrap_or(&Value::Null));
            match (energy, price) {
                (Ok(e), Ok(p)) => {
                    // 重复时段必须报错：静默覆盖会让汇总表少一行数据而不留痕迹。
                    if by_hour.contains_key(&slot) {
                        return Err(format!(
                            "{} / {}：时段重复 {}，停止汇总",
                            label(&payload["filename"]),
                            label(&sheet["name"]),
                            slot
                        )
                        .into());
                    }
                    by_hour.insert(slot, (e, p));
                }
                _ => {
                    return Err(format!(
                        "{} / {} / {}：电量或电价缺失或无效",
                        label(&payload["filename"]),
                        label(&sheet["name"]),
                        slot
                    )
                    .into())
                }
            }
        }
        let missing: Vec<_> = (0..24)
            .map(|h| format!("{:02}:00", h))
            .filter(|h| !by_hour.contains_key(h))
            .collect();
        if !missing.is_empty() {
            return Err(format!(
                "{} / {}：缺少时段 {}",
                label(&payload["filename"]),
                label(&sheet["name"]),
                missing.join(", ")
            )
            .into());
        }
        let title = label(&sheet["name"]);
        // Match the first #digits marker anywhere, as Python re.search does;
        // descriptive # characters before the unit marker are valid titles.
        let digits = title.split('#').skip(1).find_map(|tail| {
            let digits: String = tail.chars().take_while(|c| c.is_ascii_digit()).collect();
            if digits.is_empty() {
                None
            } else {
                Some(digits)
            }
        });
        let unit = if let Some(digits) = digits {
            let normalized = digits.trim_start_matches('0');
            format!(
                "{}号机",
                if normalized.is_empty() {
                    "0"
                } else {
                    normalized
                }
            )
        } else {
            title.trim().to_string()
        };
        out.push(json!({"unit_name":unit,"energy":by_hour.values().map(|p|p.0.clone()).collect::<Vec<_>>(),"price":by_hour.values().map(|p|p.1.clone()).collect::<Vec<_>>()}));
    }
    Ok(json!(out))
}
pub fn execute(payload: &Value) -> Result<Value> {
    COMPENSATED_SUM.with(|mode| mode.set(payload["_compensated_sum"].as_bool().unwrap_or(true)));
    match payload["action"].as_str().unwrap_or("") {
        "offer_merge" => Ok(merge(&payload["segments"])),
        "classify" => Ok(classify(
            &payload["item"],
            payload["compare_mode"].as_str().unwrap_or(""),
        )),
        "offers" => list(&payload["points"])
            .iter()
            .map(|p| offer(&payload["card"], n(&p[0]), n(&p[1])))
            .collect::<Result<Vec<_>>>()
            .map(|v| json!(v)),
        "fill_summary" => Ok(fill_summary(payload)),
        "company_summary" => company_summary(payload),
        "representative" => Ok(representative(payload)),
        "unit_order" => Ok(unit_order(payload)),
        "rank" => Ok(rank(payload)),
        "start_stop" => Ok(json!(start_stop(list(&payload["rows"])))),
        "deviations" => deviations(payload),
        "offer" => offer(
            &payload["card"],
            field(payload, "clearing_mwh"),
            field(payload, "clearing_price"),
        ),
        "report" => report(payload),
        "report_file" => report_file(payload),
        "deviations_file" => deviations_file(payload),
        "report_summary" => summary_parse_report(&payload["sheets"]).map_err(|error| {
            if let Some((prefix, _)) = error.to_string().split_once("当前工作表：") {
                if let Some(names) = payload["available_sheets"].as_array() {
                    return format!(
                        "{}当前工作表：{}",
                        prefix,
                        names.iter().map(label).collect::<Vec<_>>().join("、")
                    )
                    .into();
                }
            }
            error
        }),
        "report_offers" => Ok(parse_offers(&payload["rows"])),
        "report_blocks" => Ok(parse_blocks(
            &payload["rows"],
            payload["company"].as_str().unwrap_or(""),
        )),
        "report_renewables" => {
            let (h, s) = parse_renewables(&payload["sheets"]);
            Ok(json!({"hourly":h,"summary":s}))
        }
        "aggregate" => Ok(aggregate(&payload["points"])),
        "summary_parse" => summary_parse(payload),
        "summary_parse_file" => summary_parse_file(payload),
        "node_prices" => node_prices(payload),
        other => Err(format!("unknown trading action: {}", other).into()),
    }
}
fn fill_summary(payload: &Value) -> Value {
    let mut summary = payload["summary"].clone();
    for units in payload["companies"]
        .as_object()
        .into_iter()
        .flat_map(|m| m.values())
    {
        for unit in list(units) {
            let Some(name) = unit.as_str() else {
                continue;
            };
            if RENEWABLE.contains(&name) {
                continue;
            }
            if let Some(data) = payload["hourly"].get(name) {
                let mut base = summary[name].as_object().cloned().unwrap_or_default();
                base.extend(aggregate(data).as_object().unwrap().clone());
                summary[name] = Value::Object(base);
            }
        }
    }
    summary
}
fn company_summary(payload: &Value) -> Result<Value> {
    let summary = &payload["summary"];
    let company = payload["company"].as_str().unwrap_or("");
    if payload["compare_mode"] == "dayahead_vs_ml" && summary.get(company).is_some() {
        let mut item = summary[company].clone();
        // Python evaluates dict.get's default eagerly: preserve null errors.
        if item.get("dev_price").is_some_and(Value::is_null) {
            return Err("unsupported operand type(s) for +: 'NoneType' and number".into());
        }
        let defaults = [
            (
                "ml_price_avg",
                field(&item, "dev_price") + field(&item, "da_price"),
            ),
            ("dev_ml_mwh", field(&item, "dev_mwh")),
            ("profit_ml_wanyuan", field(&item, "profit_wanyuan")),
            ("rt_mwh", 0.),
            ("rt_price_avg", 0.),
            ("profit_rt_wanyuan", 0.),
        ];
        for (k, v) in defaults {
            if item.get(k).is_none() {
                item[k] = json!(v);
            }
        }
        if item.get("dev_rt_mwh").is_none() {
            item["dev_rt_mwh"] = json!(field(&item, "rt_mwh") - field(&item, "da_mwh"));
        }
        return Ok(item);
    }
    let units = list(&payload["units"]);
    let sum = |key: &str| {
        py_sum(
            units
                .iter()
                .map(|u| field(&summary[u.as_str().unwrap_or("")], key)),
        )
    };
    let (da, rt, ml) = (sum("da_mwh"), sum("rt_mwh"), sum("ml_mwh"));
    let avg = |q: &str, p: &str, total: f64| {
        if total == 0. {
            0.
        } else {
            py_sum(units.iter().map(|u| {
                let s = &summary[u.as_str().unwrap_or("")];
                field(s, q) * field(s, p)
            })) / total
        }
    };
    let profit_ml = py_sum(units.iter().map(|u| {
        let s = &summary[u.as_str().unwrap_or("")];
        s.get("profit_ml_wanyuan")
            .map(n)
            .unwrap_or_else(|| field(s, "profit_wanyuan"))
    }));
    let mut item = json!({"da_mwh":da,"da_price":avg("da_mwh","da_price",da),"rt_mwh":rt,"rt_price_avg":avg("rt_mwh","rt_price_avg",rt),"ml_mwh":ml,"ml_price_avg":avg("ml_mwh","ml_price_avg",ml),"dev_ml_mwh":da-ml,"profit_ml_wanyuan":profit_ml,"dev_rt_mwh":rt-da,"profit_rt_wanyuan":sum("profit_rt_wanyuan")});
    if summary.get(company).is_some() {
        item["full_price"] = summary[company]["full_price"].clone();
    }
    Ok(item)
}
fn representative(payload: &Value) -> Value {
    let mut points = Vec::new();
    let realtime = payload["compare_mode"] == "realtime_vs_dayahead";
    let mode = payload["compare_mode"].as_str().unwrap_or("");
    for unit in list(&payload["units"]) {
        for point in list(&payload["hourly"][unit.as_str().unwrap_or("")]) {
            let mut p = point.clone();
            p["unit"] = unit.clone();
            let dev = if realtime {
                field(&p, "rt") - field(&p, "da")
            } else {
                field(&p, "da") - field(&p, "ml")
            };
            let diff = if realtime {
                field(&p, "rt_price") - field(&p, "da_price")
            } else {
                field(&p, "da_price") - field(&p, "ml_price")
            };
            let profit =
                dev * if !realtime && !p["cost"].is_null() && field(&p, "cost") != 0. {
                    field(&p, "da_price") - field(&p, "cost")
                } else {
                    diff
                } / 10000.;
            p["dev"] = json!(dev);
            p["price_diff"] = json!(diff);
            p["profit"] = json!(profit);
            p["type"] = classify(&p, mode);
            points.push(p);
        }
    }
    let limit = payload["limit"].as_i64().unwrap_or(5);
    let mut results = Vec::new();
    for category in TYPES {
        let mut chosen: Vec<_> = points
            .iter()
            .filter(|p| p["type"] == category)
            .cloned()
            .collect();
        chosen.sort_by(|a, b| {
            field(b, "profit")
                .abs()
                .total_cmp(&field(a, "profit").abs())
        });
        let take = if limit < 0 {
            chosen.len().saturating_sub((-limit) as usize)
        } else {
            limit as usize
        };
        results.extend(chosen.into_iter().take(take));
    }
    let hour = |v: &Value| {
        label(&v["time"])
            .split(':')
            .next()
            .unwrap_or("")
            .parse::<i64>()
            .unwrap_or(0)
    };
    results.sort_by(|a, b| {
        label(&a["unit"])
            .cmp(&label(&b["unit"]))
            .then_with(|| hour(a).cmp(&hour(b)))
    });
    json!(results)
}
fn unit_order(payload: &Value) -> Value {
    let units = list(&payload["units"]);
    let station = list(&payload["station_order"]);
    let mut indices: Vec<usize> = (0..units.len()).collect();
    let key = |i: usize| {
        let u = &units[i];
        let name = label(&u["unit_name"]);
        let rank = name
            .strip_suffix("号机")
            .and_then(|s| {
                if !s.is_empty() && s.chars().all(|c| c.is_ascii_digit()) {
                    s.parse::<u64>().ok()
                } else {
                    None
                }
            })
            .unwrap_or(9999);
        (
            station
                .iter()
                .position(|s| s == &u["station_key"])
                .unwrap_or(9999),
            rank,
            name,
        )
    };
    indices.sort_by_key(|i| key(*i));
    json!(indices)
}
fn start_stop(rows: &[Value]) -> bool {
    let mut statuses: BTreeMap<String, (bool, bool)> = BTreeMap::new();
    for row in rows {
        let status = statuses.entry(label(&row["unit"])).or_default();
        if field(row, "clearing_mwh").abs() <= 0.05 {
            status.0 = true;
        } else {
            status.1 = true;
        }
    }
    statuses.values().any(|(a, b)| *a && *b)
}
fn rank(payload: &Value) -> Value {
    let rows = list(&payload["rows"]);
    let mut dates: BTreeMap<String, Vec<Value>> = BTreeMap::new();
    for row in rows {
        dates
            .entry(label(&row["date"]))
            .or_default()
            .push(row.clone());
    }
    let excluded: BTreeSet<_> = dates
        .iter()
        .filter(|(_, rs)| start_stop(rs))
        .map(|(d, _)| d.clone())
        .collect();
    let mut grouped: Vec<((String, String), Vec<Value>)> = Vec::new();
    for row in rows {
        let key = (label(&row["market_type"]), label(&row["date"]));
        if let Some((_, rs)) = grouped.iter_mut().find(|(k, _)| *k == key) {
            rs.push(row.clone());
        } else {
            grouped.push((key, vec![row.clone()]));
        }
    }
    let mut scores = Vec::new();
    for ((market, date), rs) in grouped {
        if excluded.contains(&date) {
            continue;
        }
        let total = py_sum(rs.iter().map(|r| field(r, "deviation_mw")));
        let rounded = format!("{:.6}", total).parse::<f64>().unwrap();
        let count = rs
            .iter()
            .map(|r| label(&r["unit"]))
            .collect::<BTreeSet<_>>()
            .len();
        scores.push(json!({"market_type":market,"date":date,"total_deviation_mw":rounded,"unit_count":count,"point_count":rs.len(),"source_file":rs[0]["source_file"]}));
    }
    scores
        .sort_by(|a, b| field(b, "total_deviation_mw").total_cmp(&field(a, "total_deviation_mw")));
    let mut limited = Vec::new();
    let top = payload["top"].as_i64().unwrap_or(10);
    for market in ["日前", "实时"] {
        let matches: Vec<_> = scores
            .iter()
            .filter(|s| s["market_type"] == market)
            .cloned()
            .collect();
        let take = if top < 0 {
            matches.len().saturating_sub((-top) as usize)
        } else {
            top as usize
        };
        limited.extend(matches.into_iter().take(take));
    }
    json!({"scores":limited,"excluded":excluded.into_iter().map(|d|json!([d,"存在机组出力状态变化"])).collect::<Vec<_>>()})
}
fn deviations(payload: &Value) -> Result<Value> {
    let mut rows = Vec::new();
    let filters = list(&payload["unit_filters"]);
    let order = list(&payload["unit_order"]);
    for unit in order {
        let name = unit.as_str().unwrap_or("");
        if !filters.is_empty()
            && !filters
                .iter()
                .any(|f| name.contains(f.as_str().unwrap_or("")))
        {
            continue;
        }
        let card = &payload["offer_cards"][name];
        if card.is_null() {
            continue;
        }
        for point in list(&payload["hourly"][name]) {
            for (market, q, p) in [("日前", "da", "da_price"), ("实时", "rt", "rt_price")] {
                let mwh = field(point, q);
                let price = field(point, p);
                if market == "实时" && mwh.abs() <= 1e-6 && price.abs() <= 1e-6 {
                    continue;
                }
                let result = offer(card, mwh, price)?;
                let normal = &result["range"];
                if normal["usable"] != true {
                    continue;
                }
                let output = if mwh.abs() <= 0.05 {
                    0.
                } else {
                    mwh / (1. - field(card, "plant_rate"))
                };
                let distance = if !normal["lower"].is_null() && output < field(normal, "lower") {
                    field(normal, "lower") - output
                } else if !normal["upper"].is_null() && output > field(normal, "upper") {
                    output - field(normal, "upper")
                } else {
                    0.
                };
                rows.push(json!({"market_type":market,"date":payload["date"],"unit":name,"time":text(&point["time"]),"clearing_mwh":mwh,"clearing_price":price,"plant_output":output,"normal_range":normal["label"],"deviation_mw":distance,"source_file":payload["source_file"]}));
            }
        }
    }
    Ok(json!(rows))
}

fn exact_fsum(values: impl IntoIterator<Item = f64>) -> f64 {
    let mut partials: Vec<f64> = Vec::new();
    for mut x in values {
        let mut i = 0;
        for j in 0..partials.len() {
            let mut y = partials[j];
            if x.abs() < y.abs() {
                std::mem::swap(&mut x, &mut y);
            }
            let hi = x + y;
            let lo = y - (hi - x);
            if lo != 0.0 {
                partials[i] = lo;
                i += 1;
            }
            x = hi;
        }
        partials.truncate(i);
        partials.push(x);
    }
    let mut total = 0.0;
    for p in partials.into_iter().rev() {
        total += p;
    }
    total
}

fn data_trimmed_text(cell: &Data) -> String {
    match cell {
        Data::Empty => String::new(),
        Data::String(s) => s.trim().to_string(),
        Data::Int(0) => String::new(),
        Data::Int(v) => v.to_string(),
        Data::Float(v) if *v == 0.0 => String::new(),
        Data::Float(v) => v.to_string(),
        Data::Bool(false) => String::new(),
        Data::Bool(true) => "True".to_string(),
        Data::DateTime(v) => v.as_f64().to_string(),
        Data::DateTimeIso(s) | Data::DurationIso(s) => s.trim().to_string(),
        Data::Error(e) => e.to_string().trim().to_string(),
    }
}

fn data_price_float(cell: &Data) -> Option<f64> {
    match cell {
        Data::Int(v) => Some(*v as f64),
        Data::Float(v) if v.is_finite() => Some(*v),
        Data::String(s) => s.trim().parse::<f64>().ok().filter(|v| v.is_finite()),
        _ => None,
    }
}

fn is_offshore_node(node: &str) -> bool {
    node.contains("海风") || node.contains("升压站")
}

fn node_prices(payload: &Value) -> Result<Value> {
    let path = payload["path"].as_str().ok_or("missing path")?;
    let filename = payload["filename"]
        .as_str()
        .map(str::to_string)
        .unwrap_or_else(|| {
            std::path::Path::new(path)
                .file_name()
                .and_then(|n| n.to_str())
                .unwrap_or(path)
                .to_string()
        });
    let slots: Vec<String> = (0..24)
        .flat_map(|h| [0, 15, 30, 45].into_iter().map(move |m| format!("{h:02}:{m:02}")))
        .collect();
    let groups: BTreeMap<String, Vec<String>> = match payload.get("node_groups") {
        Some(groups) => serde_json::from_value(groups.clone())?,
        None => BTreeMap::new(),
    };
    let selected: BTreeSet<&str> = groups.values().flatten().map(String::as_str).collect();
    let mut book: Xlsx<_> = open_workbook(path)?;
    let sheet_names = book.sheet_names().to_vec();
    let mut nodes: Vec<(String, Vec<f64>)> = Vec::new();
    let mut node_index: HashMap<String, usize> = HashMap::new();
    let mut province_prices: Option<Vec<f64>> = None;
    let mut matched_sheets: Vec<String> = Vec::new();
    for (sheet_index, sheet_title) in sheet_names.iter().enumerate() {
        let range = book.worksheet_range(sheet_title)?;
        let Some((row_offset, col_offset)) = range.start() else {
            continue;
        };
        if row_offset > 0 {
            continue;
        }
        let col_offset = col_offset as usize;
        let mut rows_iter = range.rows();
        let Some(header_row) = rows_iter.next() else {
            continue;
        };
        let mut headers = vec![String::new(); col_offset];
        headers.extend(header_row.iter().map(data_trimmed_text));
        let Some(node_col) = headers.iter().position(|h| h == "节点名称") else {
            continue;
        };
        let Some(item_col) = headers.iter().position(|h| h == "数据项") else {
            continue;
        };
        let mut columns = Vec::with_capacity(96);
        for slot in &slots {
            let mut found = None;
            let mut count = 0usize;
            for (idx, h) in headers.iter().enumerate() {
                if h == slot {
                    if found.is_none() {
                        found = Some(idx);
                    }
                    count += 1;
                }
            }
            if count != 1 {
                return Ok(json!({
                    "error": format!("{filename} / {sheet_title}：96 点表头缺失或重复 {slot}")
                }));
            }
            columns.push(found.unwrap());
        }
        let mut sheet_matched = false;
        fn get_cell(row: &[Data], col: usize, offset: usize) -> Option<&Data> {
            col.checked_sub(offset).and_then(|i| row.get(i))
        }
        for row in rows_iter {
            let node = get_cell(row, node_col, col_offset)
                .map(data_trimmed_text)
                .unwrap_or_default();
            let province = sheet_index == 1 && node == "全省";
            if !province && !is_offshore_node(&node) && !selected.contains(node.as_str()) {
                continue;
            }
            let item_ok = matches!(get_cell(row, item_col, col_offset), Some(Data::String(s)) if s.contains("电价"));
            if !item_ok {
                return Ok(json!({
                    "error": format!("{filename} / {node}：数据项不是电价")
                }));
            }
            let mut values = Vec::with_capacity(96);
            for (slot, &col) in slots.iter().zip(&columns) {
                let Some(val) = get_cell(row, col, col_offset).and_then(data_price_float) else {
                    return Ok(json!({
                        "error": format!("{filename} / {node} / {slot}：电价缺失或无效")
                    }));
                };
                values.push(val);
            }
            sheet_matched = true;
            if province {
                if let Some(prev) = &province_prices {
                    if prev != &values {
                        return Ok(json!({
                            "error": format!("{filename}：节点重复 {node}，96 点电价不一致，停止汇总")
                        }));
                    }
                    continue;
                }
                province_prices = Some(values);
            } else if let Some(&idx) = node_index.get(&node) {
                if nodes[idx].1 != values {
                    return Ok(json!({
                        "error": format!("{filename}：节点重复 {node}，96 点电价不一致，停止汇总")
                    }));
                }
                continue;
            } else {
                node_index.insert(node.clone(), nodes.len());
                nodes.push((node, values));
            }
        }
        if sheet_matched {
            matched_sheets.push(sheet_title.clone());
        }
    }
    let offshore: Vec<_> = nodes
        .iter()
        .filter(|(node, _)| is_offshore_node(node))
        .map(|(_, values)| values)
        .collect();
    if offshore.is_empty() {
        return Ok(json!({"error": format!("{filename}：没有找到名称含海风或升压站的节点")}));
    }
    let Some(province_prices) = province_prices else {
        return Ok(json!({"error": format!("{filename}：第二个工作表中没有找到全省 96 点电价")}));
    };
    let mut group_prices = BTreeMap::new();
    let mut group_counts = BTreeMap::new();
    for (group, names) in &groups {
        let rows: Vec<_> = names
            .iter()
            .filter_map(|name| node_index.get(name).map(|&idx| &nodes[idx].1))
            .collect();
        group_counts.insert(group, rows.len());
        if !rows.is_empty() {
            group_prices.insert(group, node_point_means(&rows));
        }
    }
    Ok(json!({
        "prices": node_point_means(&offshore),
        "count": offshore.len(),
        "province_prices": province_prices,
        "group_prices": group_prices,
        "group_counts": group_counts,
        "matched_sheets": matched_sheets,
    }))
}

fn node_point_means(rows: &[&Vec<f64>]) -> Vec<f64> {
    (0..96)
        .map(|i| exact_fsum(rows.iter().map(|values| values[i])) / rows.len() as f64)
        .collect()
}

fn calamine_to_domain_value(cell: &Data) -> Value {
    match cell {
        Data::Empty => Value::Null,
        Data::String(s) => Value::String(s.clone()),
        Data::Bool(b) => Value::Bool(*b),
        Data::Int(v) => json!(v),
        Data::Float(v) if v.is_finite() => json!(v),
        Data::Float(_) => Value::Null,
        Data::DateTime(dt) => {
            let serial = dt.as_f64();
            if (0.0..1.0).contains(&serial) {
                let total_secs = (serial * 86400.0).round() as u64;
                let hour = (total_secs / 3600) % 24;
                json!({"__toolbox_cell_type": "time", "hour": hour})
            } else if (1.0..=2_958_465.0).contains(&serial) {
                let days = serial.floor() as i64;
                let secs = ((serial - serial.floor()) * 86400.0).round() as i64;
                let adj_days = if days > 0 && days < 60 { days + 1 } else { days };
                if let Some(base) = chrono::NaiveDate::from_ymd_opt(1899, 12, 30) {
                    if let (Some(day_delta), Some(sec_delta)) = (
                        chrono::Duration::try_days(adj_days),
                        chrono::Duration::try_seconds(secs),
                    ) {
                        if let Some(dt_val) = base
                            .and_hms_opt(0, 0, 0)
                            .and_then(|d| d.checked_add_signed(day_delta))
                            .and_then(|d| d.checked_add_signed(sec_delta))
                        {
                            return Value::String(dt_val.format("%Y-%m-%d %H:%M:%S").to_string());
                        }
                    }
                }
                json!(serial)
            } else if serial.is_finite() {
                json!(serial)
            } else {
                Value::Null
            }
        }
        Data::DateTimeIso(s) | Data::DurationIso(s) => Value::String(s.clone()),
        Data::Error(e) => Value::String(e.to_string()),
    }
}

fn read_declared_max_row(zip: &mut ZipArchive<File>, entry_path: &str) -> Result<usize> {
    let xml = read_zip_text(zip, entry_path)?;
    let mut reader = XmlReader::from_str(&xml);
    reader.config_mut().expand_empty_elements = true;
    let mut declared = 0usize;
    let mut max_row_attr = 0usize;
    loop {
        match reader.read_event()? {
            Event::Start(e) => match e.local_name().as_ref() {
                b"dimension" => {
                    for attr in e.attributes() {
                        let attr = attr?;
                        if attr.key.as_ref() == b"ref" {
                            let val = attr.decoded_and_normalized_value(
                                quick_xml::XmlVersion::Implicit1_0,
                                reader.decoder(),
                            )?;
                            let end = val.split(':').last().unwrap_or(&val);
                            if let Ok((r, _)) = crate::cells::coordinate(end) {
                                declared = r as usize;
                            }
                        }
                    }
                    if declared > 0 {
                        return Ok(declared);
                    }
                }
                b"row" => {
                    for attr in e.attributes() {
                        let attr = attr?;
                        if attr.key.as_ref() == b"r" {
                            let val = attr.decoded_and_normalized_value(
                                quick_xml::XmlVersion::Implicit1_0,
                                reader.decoder(),
                            )?;
                            if let Ok(r) = val.parse::<usize>() {
                                max_row_attr = max_row_attr.max(r);
                            }
                        }
                    }
                }
                _ => {}
            },
            Event::Eof => break,
            _ => {}
        }
    }
    Ok(declared.max(max_row_attr))
}

fn load_domain_sheets(path: &str, selected: &[&str]) -> Result<(Value, Vec<String>)> {
    let mut book: Xlsx<_> = open_workbook(path)?;
    let available = book.sheet_names().to_vec();
    let mut zip = ZipArchive::new(File::open(path)?)?;
    let (sheet_paths, _) = load_sheet_paths_and_formats(&mut zip)?;
    let mut sheets = Map::new();
    for name in &available {
        if !selected.contains(&name.as_str()) {
            continue;
        }
        let range = book.worksheet_range(name)?;
        let mut rows = if let Some((row_offset, col_offset)) = range.start() {
            let mut out = Vec::with_capacity(row_offset as usize + range.height());
            for _ in 0..row_offset {
                out.push(Value::Array(Vec::new()));
            }
            for row in range.rows() {
                let mut vals = vec![Value::Null; col_offset as usize];
                vals.extend(row.iter().map(calamine_to_domain_value));
                out.push(Value::Array(vals));
            }
            out
        } else {
            Vec::new()
        };
        if THERMAL.contains(&name.as_str()) {
            if let Some(entry_path) = sheet_paths.get(name) {
                if let Ok(declared_rows) = read_declared_max_row(&mut zip, entry_path) {
                    // parse_blocks scans at most 30 rows past the last non-empty row;
                    // cap trailing empty padding to avoid 1M-row OOM on whole-column styles.
                    let target_len = declared_rows.min(rows.len().saturating_add(64));
                    while rows.len() < target_len {
                        rows.push(Value::Array(Vec::new()));
                    }
                }
            }
        }
        sheets.insert(name.clone(), Value::Array(rows));
    }
    Ok((Value::Object(sheets), available))
}

fn report_file(payload: &Value) -> Result<Value> {
    let path = payload["path"].as_str().ok_or("missing path")?;
    const REPORT_SHEETS: [&str; 10] = [
        "日前",
        "新",
        "快报",
        "运行补偿",
        "汕头",
        "海门",
        "东莞",
        "海风",
        "鮀莲",
        "归湖",
    ];
    let (sheets, available) = load_domain_sheets(path, &REPORT_SHEETS)?;
    let input = json!({
        "sheets": sheets,
        "companies": payload["companies"],
    });
    match report(&input) {
        Ok(value) => Ok(value),
        Err(error) => {
            let mut message = error.to_string();
            if let Some((prefix, _)) = message.split_once("当前工作表：") {
                message = format!("{}当前工作表：{}", prefix, available.join("、"));
            }
            let error_type = if message.starts_with("Worksheet ")
                && message.ends_with(" does not exist.")
            {
                "KeyError"
            } else {
                "ValueError"
            };
            Ok(json!({"error": message, "error_type": error_type}))
        }
    }
}

fn deviations_file(payload: &Value) -> Result<Value> {
    let path = payload["path"].as_str().ok_or("missing path")?;
    const DEV_SHEETS: [&str; 4] = ["运行补偿", "汕头", "海门", "东莞"];
    let (sheets, _) = load_domain_sheets(path, &DEV_SHEETS)?;
    if sheets.get("运行补偿").is_none() {
        return Ok(json!({
            "error": "Worksheet 运行补偿 does not exist.",
            "error_type": "KeyError",
        }));
    }
    let cards = parse_offers(&sheets["运行补偿"]);
    let mut hourly = Map::new();
    let mut unit_order = Vec::new();
    for plant in THERMAL {
        if let Some(rows) = sheets.get(plant) {
            let blocks = parse_blocks(rows, plant);
            hourly.extend(blocks["hourly"].as_object().unwrap().clone());
            unit_order.extend(list(&blocks["unit_order"]).iter().cloned());
        }
    }
    let rows = deviations(&json!({
        "date": payload["date"],
        "source_file": payload["source_file"],
        "unit_order": unit_order,
        "hourly": hourly,
        "offer_cards": cards,
        "unit_filters": payload["unit_filters"],
    }))?;
    Ok(json!({"rows": rows}))
}

fn builtin_number_format(id: u32) -> &'static str {
    match id {
        0 => "General",
        1 => "0",
        2 => "0.00",
        3 => "#,##0",
        4 => "#,##0.00",
        5 => "\"$\"#,##0_);(\"$\"#,##0)",
        6 => "\"$\"#,##0_);[Red](\"$\"#,##0)",
        7 => "\"$\"#,##0.00_);(\"$\"#,##0.00)",
        8 => "\"$\"#,##0.00_);[Red](\"$\"#,##0.00)",
        9 => "0%",
        10 => "0.00%",
        11 => "0.00E+00",
        12 => "# ?/?",
        13 => "# ??/??",
        14 => "mm-dd-yy",
        15 => "d-mmm-yy",
        16 => "d-mmm",
        17 => "mmm-yy",
        18 => "h:mm AM/PM",
        19 => "h:mm:ss AM/PM",
        20 => "h:mm",
        21 => "h:mm:ss",
        22 => "m/d/yy h:mm",
        37 => "#,##0_);(#,##0)",
        38 => "#,##0_);[Red](#,##0)",
        39 => "#,##0.00_);(#,##0.00)",
        40 => "#,##0.00_);[Red](#,##0.00)",
        41 => "_(* #,##0_);_(* \\(#,##0\\);_(* \"-\"_);_(@_)",
        42 => "_(\"$\"* #,##0_);_(\"$\"* \\(#,##0\\);_(\"$\"* \"-\"_);_(@_)",
        43 => "_(* #,##0.00_);_(* \\(#,##0.00\\);_(* \"-\"??_);_(@_)",
        44 => "_(\"$\"* #,##0.00_)_(\"$\"* \\(#,##0.00\\)_(\"$\"* \"-\"??_)_(@_)",
        45 => "mm:ss",
        46 => "[h]:mm:ss",
        47 => "mmss.0",
        48 => "##0.0E+0",
        49 => "@",
        _ => "General",
    }
}

fn resolve_zip_target(target: &str) -> Result<String> {
    let full = if target.starts_with('/') {
        target[1..].to_string()
    } else {
        format!("xl/{target}")
    };
    let mut parts = Vec::new();
    for part in full.split('/') {
        match part {
            "" | "." => (),
            ".." => {
                parts.pop().ok_or("invalid worksheet relationship")?;
            }
            other => parts.push(other),
        }
    }
    Ok(parts.join("/"))
}

fn read_zip_text(zip: &mut ZipArchive<File>, entry: &str) -> Result<String> {
    let mut text = String::new();
    zip.by_name(entry)?.read_to_string(&mut text)?;
    Ok(text)
}

fn load_sheet_paths_and_formats(
    zip: &mut ZipArchive<File>,
) -> Result<(HashMap<String, String>, Vec<String>)> {
    let mut sheet_rids = Vec::new();
    {
        let wb_xml = read_zip_text(zip, "xl/workbook.xml")?;
        let mut reader = XmlReader::from_str(&wb_xml);
        reader.config_mut().expand_empty_elements = true;
        loop {
            match reader.read_event()? {
                Event::Start(e) if e.local_name().as_ref() == b"sheet" => {
                    let mut name = None;
                    let mut rid = None;
                    for attr in e.attributes() {
                        let attr = attr?;
                        let key = attr.key.as_ref();
                        let val = attr
                            .decoded_and_normalized_value(
                                quick_xml::XmlVersion::Implicit1_0,
                                reader.decoder(),
                            )?
                            .into_owned();
                        if key == b"name" {
                            name = Some(val);
                        } else if key.ends_with(b":id") {
                            rid = Some(val);
                        }
                    }
                    if let (Some(n), Some(r)) = (name, rid) {
                        sheet_rids.push((n, r));
                    }
                }
                Event::Eof => break,
                _ => {}
            }
        }
    }
    let mut rels = HashMap::new();
    {
        let rels_xml = read_zip_text(zip, "xl/_rels/workbook.xml.rels")?;
        let mut reader = XmlReader::from_str(&rels_xml);
        reader.config_mut().expand_empty_elements = true;
        loop {
            match reader.read_event()? {
                Event::Start(e) if e.local_name().as_ref() == b"Relationship" => {
                    let mut id = None;
                    let mut target = None;
                    for attr in e.attributes() {
                        let attr = attr?;
                        let val = attr
                            .decoded_and_normalized_value(
                                quick_xml::XmlVersion::Implicit1_0,
                                reader.decoder(),
                            )?
                            .into_owned();
                        match attr.key.as_ref() {
                            b"Id" => id = Some(val),
                            b"Target" => target = Some(val),
                            _ => {}
                        }
                    }
                    if let (Some(i), Some(t)) = (id, target) {
                        rels.insert(i, t);
                    }
                }
                Event::Eof => break,
                _ => {}
            }
        }
    }
    let mut sheet_paths = HashMap::new();
    for (name, rid) in sheet_rids {
        if let Some(target) = rels.get(&rid) {
            sheet_paths.insert(name, resolve_zip_target(target)?);
        }
    }

    let mut custom_formats: HashMap<u32, String> = HashMap::new();
    let mut format_ids: Vec<u32> = Vec::new();
    if let Ok(styles_xml) = read_zip_text(zip, "xl/styles.xml") {
        let mut reader = XmlReader::from_str(&styles_xml);
        reader.config_mut().expand_empty_elements = true;
        let mut in_cell_xfs = false;
        loop {
            match reader.read_event()? {
                Event::Start(e) => match e.local_name().as_ref() {
                    b"numFmt" => {
                        let mut id = None;
                        let mut code = None;
                        for attr in e.attributes() {
                            let attr = attr?;
                            let val = attr
                                .decoded_and_normalized_value(
                                    quick_xml::XmlVersion::Implicit1_0,
                                    reader.decoder(),
                                )?
                                .into_owned();
                            match attr.key.as_ref() {
                                b"numFmtId" => id = val.parse::<u32>().ok(),
                                b"formatCode" => code = Some(val),
                                _ => {}
                            }
                        }
                        if let (Some(i), Some(c)) = (id, code) {
                            custom_formats.insert(i, c);
                        }
                    }
                    b"cellXfs" => in_cell_xfs = true,
                    b"xf" if in_cell_xfs => {
                        let mut num_fmt_id = 0u32;
                        for attr in e.attributes() {
                            let attr = attr?;
                            if attr.key.as_ref() == b"numFmtId" {
                                let val = attr.decoded_and_normalized_value(
                                    quick_xml::XmlVersion::Implicit1_0,
                                    reader.decoder(),
                                )?;
                                if let Ok(parsed) = val.parse::<u32>() {
                                    num_fmt_id = parsed;
                                }
                            }
                        }
                        format_ids.push(num_fmt_id);
                    }
                    _ => {}
                },
                Event::End(e) if e.local_name().as_ref() == b"cellXfs" => {
                    in_cell_xfs = false;
                }
                Event::Eof => break,
                _ => {}
            }
        }
    }
    if format_ids.is_empty() {
        format_ids.push(0);
    }
    let xf_formats = format_ids
        .into_iter()
        .map(|id| {
            custom_formats
                .get(&id)
                .cloned()
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| builtin_number_format(id).to_string())
        })
        .collect();
    Ok((sheet_paths, xf_formats))
}

fn read_column_styles(
    zip: &mut ZipArchive<File>,
    entry_path: &str,
    col_a: u32,
    col_b: u32,
) -> Result<HashMap<(u32, u32), u32>> {
    let xml = read_zip_text(zip, entry_path)?;
    let mut reader = XmlReader::from_str(&xml);
    reader.config_mut().expand_empty_elements = true;
    let mut styles = HashMap::new();
    loop {
        match reader.read_event()? {
            Event::Start(e) if e.local_name().as_ref() == b"c" => {
                let mut coord = None;
                let mut style = None;
                for attr in e.attributes() {
                    let attr = attr?;
                    match attr.key.as_ref() {
                        b"r" => {
                            coord = Some(
                                attr.decoded_and_normalized_value(
                                    quick_xml::XmlVersion::Implicit1_0,
                                    reader.decoder(),
                                )?
                                .into_owned(),
                            )
                        }
                        b"s" => {
                            style = attr
                                .decoded_and_normalized_value(
                                    quick_xml::XmlVersion::Implicit1_0,
                                    reader.decoder(),
                                )?
                                .parse::<u32>()
                                .ok()
                        }
                        _ => {}
                    }
                }
                if let (Some(r), Some(s)) = (coord, style) {
                    if let Ok((row, col)) = crate::cells::coordinate(&r) {
                        if col == col_a || col == col_b {
                            styles.insert((row, col), s);
                        }
                    }
                }
            }
            Event::Eof => break,
            _ => {}
        }
    }
    Ok(styles)
}

fn summary_data_numeric(cell: &Data, fmt: &str) -> Result<Value> {
    let mut format = if fmt.is_empty() {
        "General".to_string()
    } else {
        fmt.to_string()
    };
    let value = match cell {
        Data::Int(v) => *v as f64,
        Data::Float(v) if v.is_finite() => *v,
        Data::Bool(b) => {
            if *b {
                1.0
            } else {
                0.0
            }
        }
        Data::String(raw) => {
            let s = raw.replace(',', "").trim().to_string();
            if s.is_empty() {
                return Err("数值为空".into());
            }
            if format == "General" {
                if let Some((_, decimal)) = s.split_once('.') {
                    if !decimal.is_empty() && decimal.chars().all(|c| c.is_ascii_digit()) {
                        format = format!("0.{}", "0".repeat(decimal.len()));
                    }
                }
            }
            s.parse::<f64>()?
        }
        _ => return Err("数值为空".into()),
    };
    if !value.is_finite() {
        return Err("数值必须有限".into());
    }
    Ok(json!({"value": value, "number_format": format}))
}

fn summary_time_slot(cell: &Data) -> String {
    if let Data::DateTime(dt) = cell {
        let serial = dt.as_f64();
        if (0.0..1.0).contains(&serial) {
            let total_secs = (serial * 86400.0).round() as u64;
            let hour = (total_secs / 3600) % 24;
            let minute = (total_secs % 3600) / 60;
            return format!("{hour:02}:{minute:02}");
        }
    }
    let raw = data_trimmed_text(cell);
    if let Some((h, m)) = raw.split_once(':') {
        if !h.is_empty() && h.chars().all(|c| c.is_ascii_digit()) {
            if let Ok(parsed) = h.parse::<u32>() {
                return format!("{:02}:{}", parsed, m.chars().take(2).collect::<String>());
            }
        }
    }
    raw
}

fn summary_parse_file(payload: &Value) -> Result<Value> {
    let path = payload["path"].as_str().ok_or("missing path")?;
    let filename = payload["filename"]
        .as_str()
        .map(str::to_string)
        .unwrap_or_else(|| {
            std::path::Path::new(path)
                .file_name()
                .and_then(|n| n.to_str())
                .unwrap_or(path)
                .to_string()
        });
    let mut book: Xlsx<_> = open_workbook(path)?;
    let mut zip = ZipArchive::new(File::open(path)?)?;
    let (sheet_paths, xf_formats) = load_sheet_paths_and_formats(&mut zip)?;
    let mut out = Vec::new();
    for sheet_name in book.sheet_names().to_vec() {
        let range = book.worksheet_range(&sheet_name)?;
        let Some((row_offset, col_offset)) = range.start() else {
            continue;
        };
        if row_offset > 0 {
            continue;
        }
        let col_offset = col_offset as usize;
        let mut rows_iter = range.rows();
        let Some(header_row) = rows_iter.next() else {
            continue;
        };
        let mut headers = vec![String::new(); col_offset];
        headers.extend(header_row.iter().map(data_trimmed_text));
        let find = |keyword: &str| headers.iter().position(|h| h.contains(keyword));
        let (Some(tc), Some(ec), Some(pc)) = (
            find("时刻"),
            find("电量"),
            find("结算电价").or_else(|| find("出清电价")),
        ) else {
            continue;
        };
        let col_styles = if let Some(entry_path) = sheet_paths.get(&sheet_name) {
            read_column_styles(&mut zip, entry_path, (ec + 1) as u32, (pc + 1) as u32)?
        } else {
            HashMap::new()
        };
        let format_at = |row: u32, col: u32| -> &str {
            col_styles
                .get(&(row, col))
                .and_then(|&idx| xf_formats.get(idx as usize))
                .map(String::as_str)
                .unwrap_or("General")
        };
        fn get_cell(row: &[Data], col: usize, offset: usize) -> Option<&Data> {
            col.checked_sub(offset).and_then(|i| row.get(i))
        }
        let mut by_hour: BTreeMap<String, (Value, Value)> = BTreeMap::new();
        for (idx, row) in rows_iter.enumerate() {
            let excel_row = (idx + 2) as u32;
            let Some(time_cell) = get_cell(row, tc, col_offset) else {
                continue;
            };
            let slot = summary_time_slot(time_cell);
            if !(0..24).any(|h| slot == format!("{h:02}:00")) {
                continue;
            }
            if by_hour.contains_key(&slot) {
                return Ok(json!({
                    "error": format!("{filename} / {sheet_name}：时段重复 {slot}，停止汇总")
                }));
            }
            let e_cell = get_cell(row, ec, col_offset).unwrap_or(&Data::Empty);
            let p_cell = get_cell(row, pc, col_offset).unwrap_or(&Data::Empty);
            let energy = summary_data_numeric(e_cell, format_at(excel_row, (ec + 1) as u32));
            let price = summary_data_numeric(p_cell, format_at(excel_row, (pc + 1) as u32));
            match (energy, price) {
                (Ok(e), Ok(p)) => {
                    by_hour.insert(slot, (e, p));
                }
                _ => {
                    return Ok(json!({
                        "error": format!("{filename} / {sheet_name} / {slot}：电量或电价缺失或无效")
                    }));
                }
            }
        }
        let missing: Vec<_> = (0..24)
            .map(|h| format!("{h:02}:00"))
            .filter(|h| !by_hour.contains_key(h))
            .collect();
        if !missing.is_empty() {
            return Ok(json!({
                "error": format!("{filename} / {sheet_name}：缺少时段 {}", missing.join(", "))
            }));
        }
        let digits = sheet_name.split('#').skip(1).find_map(|tail| {
            let digits: String = tail.chars().take_while(|c| c.is_ascii_digit()).collect();
            if digits.is_empty() {
                None
            } else {
                Some(digits)
            }
        });
        let unit = if let Some(digits) = digits {
            let normalized = digits.trim_start_matches('0');
            format!(
                "{}号机",
                if normalized.is_empty() {
                    "0"
                } else {
                    normalized
                }
            )
        } else {
            sheet_name.trim().to_string()
        };
        out.push(json!({
            "unit_name": unit,
            "energy": by_hour.values().map(|p| p.0.clone()).collect::<Vec<_>>(),
            "price": by_hour.values().map(|p| p.1.clone()).collect::<Vec<_>>(),
        }));
    }
    Ok(json!({"units": out}))
}

#[cfg(test)]
mod tests {
    use super::*;
    use rust_xlsxwriter::{Format, Workbook};

    #[test]
    fn summary_parse_file_reads_units_and_formats() {
        let dir = tempfile::tempdir().unwrap();
        let file = dir.path().join("日前交易结果查询.xlsx");
        let mut book = Workbook::new();
        let ws = book.add_worksheet();
        ws.set_name("汕头#01机组").unwrap();
        ws.write_string(0, 0, "时刻").unwrap();
        ws.write_string(0, 1, "日前出清电量").unwrap();
        ws.write_string(0, 2, "结算电价").unwrap();
        let e_fmt = Format::new().set_num_format("0.000");
        let p_fmt = Format::new().set_num_format("0.00");
        for h in 0..24u32 {
            ws.write_string(h + 1, 0, format!("{h}:00")).unwrap();
            ws.write_number_with_format(h + 1, 1, 100.0 + h as f64, &e_fmt)
                .unwrap();
            ws.write_number_with_format(h + 1, 2, 300.5 + h as f64, &p_fmt)
                .unwrap();
        }
        book.save(&file).unwrap();

        let res = summary_parse_file(&json!({
            "path": file.to_string_lossy(),
            "filename": "日前交易结果查询.xlsx"
        }))
        .unwrap();
        let units = res["units"].as_array().unwrap();
        assert_eq!(units.len(), 1);
        assert_eq!(units[0]["unit_name"], "1号机");
        assert_eq!(units[0]["energy"][0]["value"], 100.0);
        assert_eq!(units[0]["energy"][0]["number_format"], "0.000");
        assert_eq!(units[0]["price"][23]["value"], 323.5);
        assert_eq!(units[0]["price"][23]["number_format"], "0.00");
    }

    #[test]
    fn node_prices_reads_offshore_average_and_province() {
        let dir = tempfile::tempdir().unwrap();
        let file = dir.path().join("日前节点电价查询(2026-12-21).xlsx");
        let mut book = Workbook::new();
        let slots: Vec<String> = (0..24)
            .flat_map(|h| [0, 15, 30, 45].into_iter().map(move |m| format!("{h:02}:{m:02}")))
            .collect();
        let ws1 = book.add_worksheet();
        ws1.set_name("2026-12-21").unwrap();
        ws1.write_string(0, 0, "节点名称").unwrap();
        ws1.write_string(0, 1, "数据项").unwrap();
        for (i, slot) in slots.iter().enumerate() {
            ws1.write_string(0, (i + 2) as u16, slot).unwrap();
        }
        ws1.write_string(1, 0, "粤东海风1号").unwrap();
        ws1.write_string(1, 1, "日前节点电价").unwrap();
        ws1.write_string(2, 0, "阳江升压站").unwrap();
        ws1.write_string(2, 1, "日前节点电价").unwrap();
        ws1.write_string(3, 0, "普通220kV站").unwrap();
        ws1.write_string(3, 1, "日前节点电价").unwrap();
        for i in 0..96 {
            ws1.write_number(1, (i + 2) as u16, 100.0 + i as f64).unwrap();
            ws1.write_number(2, (i + 2) as u16, 200.0 + i as f64).unwrap();
            ws1.write_number(3, (i + 2) as u16, 999.0).unwrap();
        }
        let ws2 = book.add_worksheet();
        ws2.set_name("2026.12.21全省").unwrap();
        ws2.write_string(0, 0, "节点名称").unwrap();
        ws2.write_string(0, 1, "数据项").unwrap();
        for (i, slot) in slots.iter().enumerate() {
            ws2.write_string(0, (i + 2) as u16, slot).unwrap();
        }
        ws2.write_string(1, 0, "全省").unwrap();
        ws2.write_string(1, 1, "日前电价").unwrap();
        for i in 0..96 {
            ws2.write_number(1, (i + 2) as u16, 350.0 + i as f64).unwrap();
        }
        book.save(&file).unwrap();

        let res = node_prices(&json!({
            "path": file.to_string_lossy(),
            "filename": "日前节点电价查询(2026-12-21).xlsx"
        }))
        .unwrap();
        assert_eq!(res["count"], 2);
        assert_eq!(res["prices"][0], 150.0);
        assert_eq!(res["prices"][95], 245.0);
        assert_eq!(res["province_prices"][0], 350.0);
        assert_eq!(res["matched_sheets"], json!(["2026-12-21", "2026.12.21全省"]));
    }
}
